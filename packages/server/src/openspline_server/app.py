from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import secrets
import shutil
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import av
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from anyio import CancelScope
from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps, UnidentifiedImageError

from . import __version__
from .background import MAX_BACKGROUND_BYTES, Background
from .config import Settings
from .media import AudioTrack, VideoTrack
from .session import Session
from .socket_playback import SocketPlayback, jpeg
from .worker import CapacityError, WorkerPool

STATIC = Path(__file__).parent / "static"


def create_app(settings: Settings | None = None):
    settings = settings or Settings()
    pool = WorkerPool(settings)
    sessions = {}
    quality_jobs = {}
    quality_tasks = set()

    async def remove(id):
        s = sessions.pop(id, None)
        if s:
            async with s.close_lock:
                try:
                    await s.close()
                finally:
                    try:
                        await pool.release(s.worker, s.id)
                    finally:
                        shutil.rmtree(Path(settings.runtime_dir) / "sessions" / s.id, ignore_errors=True)

    async def reaper(stopping):
        while not stopping.is_set():
            await asyncio.sleep(5)
            await pool.recover_idle()
            for id, s in list(sessions.items()):
                now = time.monotonic()
                if (
                    s.closed
                    or now - s.created > settings.session_ttl
                    or now - s.touched > settings.idle_timeout
                ):
                    try:
                        await remove(id)
                    except Exception as exc:
                        logging.getLogger(__name__).exception("Failed to reap session %s", id)
                        # A cleanup error can replace CancelledError in a finally
                        # block. Shutdown must still stop this task on Python 3.10,
                        # which has no Task.cancelling() to inspect that request.
                        if stopping.is_set():
                            raise asyncio.CancelledError() from exc
                if stopping.is_set():
                    return

    @asynccontextmanager
    async def lifespan(app):
        Path(settings.runtime_dir).mkdir(parents=True, exist_ok=True)
        await pool.start()
        stopping = asyncio.Event()
        task = asyncio.create_task(reaper(stopping))
        yield
        stopping.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        for task in quality_tasks:
            task.cancel()
        await asyncio.gather(*quality_tasks, return_exceptions=True)
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(pool.close)
            for id in list(sessions):
                cleanup.push_async_callback(remove, id)

    app = FastAPI(title="openspline", version=__version__, lifespan=lifespan)
    app.state.pool = pool
    app.state.sessions = sessions
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.exception_handler(HTTPException)
    async def error(request, exc):
        detail = (
            exc.detail
            if isinstance(exc.detail, dict)
            else {"code": "request", "message": exc.detail}
        )
        return JSONResponse({"error": detail}, status_code=exc.status_code)

    def get(id):
        s = sessions.get(id)
        if not s or s.closed:
            raise HTTPException(404, "Unknown or closed session")
        return s

    def authorize(request, s, viewer=False):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        expected = s.viewer_token if viewer else s.publisher_token
        if not secrets.compare_digest(token, expected):
            raise HTTPException(401, "Invalid session token")
        if viewer and time.time() > s.token_expires:
            raise HTTPException(401, "Playback token expired; request a new descriptor")
        s.touch()

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/v1/demo/providers")
    async def demo_providers():
        from .demo import configured_providers

        return JSONResponse(configured_providers(), headers={"Cache-Control": "no-store"})

    @app.post("/v1/demo/quality")
    async def prepare_demo_quality(request: Request):
        body = await request.json()
        quality = body.get("quality") if isinstance(body, dict) else None
        devices = body.get("devices") if isinstance(body, dict) else None
        id = secrets.token_hex(16)
        owner = f"quality-switch:{id}"
        try:
            worker = await pool.reserve_quality_switch(quality, owner, devices)
        except ValueError as exc:
            raise HTTPException(422, {"code": "configuration", "message": str(exc)}) from exc
        except CapacityError as exc:
            raise HTTPException(429, {"code": "capacity", "message": str(exc)}) from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(
                503, {"code": "hardware", "message": "Could not read GPU availability"}
            ) from exc
        if worker is None:
            return {"id": None, "quality": quality, "state": "ready"}
        job = {"id": id, "quality": quality, "state": "checking", "error": None}
        # A single worker permits only one pending switch; retain recent completed jobs.
        while len(quality_jobs) >= 16:
            quality_jobs.pop(next(iter(quality_jobs)))
        quality_jobs[id] = job

        async def prepare():
            try:
                await pool.switch_quality(
                    worker, quality, owner, lambda state: job.update(state=state), devices
                )
                job["state"] = "ready"
            except asyncio.CancelledError:
                job.update(state="error", error="Service is shutting down")
                raise
            except Exception as exc:
                job.update(state="error", error=str(exc))

        task = asyncio.create_task(prepare())
        quality_tasks.add(task)
        task.add_done_callback(quality_tasks.discard)
        return JSONResponse(job.copy(), status_code=202, headers={"Cache-Control": "no-store"})

    @app.get("/v1/demo/gpus")
    async def demo_gpus():
        editable = len(pool.workers) == 1
        try:
            options = await pool.gpu_options() if editable else []
            message = "" if editable else "GPU assignments are managed by workers.yaml."
        except Exception:
            options, editable, message = (
                [],
                False,
                "GPU discovery is unavailable; using the configured GPUs.",
            )
        return JSONResponse(
            {
                "gpus": options,
                "editable": editable,
                "selected": pool.demo_devices,
                "message": message,
                "persistent": settings.save_demo_selection is not None,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/v1/demo/quality/{id}")
    async def demo_quality_status(id: str):
        if id not in quality_jobs:
            raise HTTPException(404, "Unknown quality preparation")
        return JSONResponse(quality_jobs[id].copy(), headers={"Cache-Control": "no-store"})

    @app.get("/readyz")
    async def ready():
        workers = [
            {
                "id": w.config.id,
                "quality": w.config.quality,
                "devices": list(w.config.devices),
                "inference_ranks": w.info.get("world_size"),
                "ready": w.ready,
                "occupied": w.owner is not None,
            }
            for w in pool.workers
        ]
        return JSONResponse(
            {
                "workers": workers,
                "backend": settings.backend,
                "demo_qualities": ["low", "high"]
                if len(pool.workers) == 1
                else sorted({w.config.quality for w in pool.workers}),
                "demo_devices": pool.demo_devices,
            },
            status_code=200 if any(w.ready for w in pool.workers) else 503,
        )

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics():
        lines = ["# TYPE openspline_worker_occupied gauge"]
        for w in pool.workers:
            label = json.dumps(w.config.id)
            lines += [
                f"openspline_worker_occupied{{worker={label}}} {int(w.owner is not None)}",
                f"openspline_worker_ready{{worker={label}}} {int(w.ready)}",
            ]
            for key in ("gpu_memory_bytes", "gpu_peak_allocated_bytes"):
                if key in w.info:
                    lines.append(f"openspline_{key}{{worker={label}}} {w.info[key]}")
        lines.append(f"openspline_sessions {len(sessions)}")
        for s in sessions.values():
            lines.append(
                f'openspline_queue_seconds{{session="{s.id}"}} {(s.timeline.submitted - s.timeline.played) / 48000}'
            )
            lines.append(f'openspline_queue_packets{{session="{s.id}"}} {s.input.qsize()}')
            lines.append(
                f'openspline_generated_ahead_seconds{{session="{s.id}"}} {(s.timeline.submitted - s.timeline.sent) / 48000}'
            )
            lines.append(
                f'openspline_unacknowledged_seconds{{session="{s.id}"}} {(s.timeline.sent - s.timeline.played) / 48000}'
            )
            for k, v in s.metrics.items():
                lines.append(f'openspline_{k}{{session="{s.id}"}} {v}')
        return "\n".join(lines) + "\n"

    @app.post("/v1/sessions", status_code=201)
    async def create(
        portrait: UploadFile = File(...),
        quality: str = Form("low"),
        background: UploadFile | None = File(None),
    ):
        if quality not in {"low", "high"}:
            raise HTTPException(422, "quality must be low or high")
        raw = await portrait.read(10 * 1024 * 1024 + 1)
        if len(raw) > 10 * 1024 * 1024:
            raise HTTPException(413, "Portrait limit is 10 MiB")
        try:
            picture = Image.open(io.BytesIO(raw))
            if picture.width * picture.height > 16_000_000:
                raise ValueError("Portrait limit is 16 megapixels")
            picture = ImageOps.exif_transpose(picture).convert("RGBA")
            # Prepare once for both idle playback and GPU conditioning. The model
            # center-crops to 512 square; packing the full photo here prevents it
            # from discarding the sides of landscape portraits (or head/chin).
            content = ImageOps.contain(picture, (512, 512), Image.Resampling.LANCZOS)
            width, height = content.size
            left, top = (512 - width) // 2, (512 - height) // 2
            alpha = Image.new("L", (512, 512), 0)
            alpha.paste(content.getchannel("A"), (left, top))
            color = picture.convert("RGB").resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
            picture = Image.new("RGB", (512, 512), color)
            picture.paste(content.convert("RGB"), (left, top))
        except (UnidentifiedImageError, ValueError, OSError, Image.DecompressionBombError) as exc:
            raise HTTPException(422, str(exc)) from exc
        compositor = None
        if background is not None:
            raw_background = await background.read(MAX_BACKGROUND_BYTES + 1)
            if len(raw_background) > MAX_BACKGROUND_BYTES:
                raise HTTPException(413, "Background limit is 25 MiB")
            try:
                compositor = await asyncio.to_thread(
                    Background, raw_background, alpha, (left, top, width, height)
                )
            except (ValueError, OSError, Image.DecompressionBombError) as exc:
                raise HTTPException(422, str(exc)) from exc
        id = secrets.token_hex(16)
        try:
            worker = await pool.acquire(quality, id)
        except CapacityError as exc:
            if compositor:
                compositor.close()
            raise HTTPException(429, {"code": "capacity", "message": str(exc)}) from exc
        except ValueError as exc:
            if compositor:
                compositor.close()
            raise HTTPException(422, {"code": "configuration", "message": str(exc)}) from exc
        folder = Path(settings.runtime_dir) / "sessions" / id
        try:
            folder.mkdir(parents=True)
            image = folder / "portrait.jpg"
            picture.save(image)
            s = Session(
                id,
                worker,
                image,
                settings,
                frame_content=(left, top, width, height),
                background=compositor,
            )
            await s.start()
        except Exception as exc:
            if compositor:
                compositor.close()
            await pool.release(worker, id)
            shutil.rmtree(folder, ignore_errors=True)
            raise HTTPException(
                503,
                {"code": "inference", "message": "Avatar preparation failed; check worker health"},
            ) from exc
        sessions[id] = s
        return {
            **s.descriptor(),
            "publisher_token": s.publisher_token,
            "quality": quality,
            "fps": worker.info["fps"],
        }

    @app.get("/v1/sessions/{id}")
    async def status(id: str, request: Request):
        s = get(id)
        authorize(request, s)
        return {
            "id": id,
            "viewer_ready": s.viewer_ready.is_set(),
            "epoch": s.epoch,
            "metrics": s.metrics,
        }

    @app.post("/v1/sessions/{id}/viewer")
    async def descriptor(id: str, request: Request):
        s = get(id)
        authorize(request, s)
        s.viewer_token = secrets.token_urlsafe(32)
        s.token_expires = time.time() + settings.token_ttl
        return s.descriptor()

    @app.delete("/v1/sessions/{id}", status_code=204)
    async def close(id: str, request: Request):
        s = sessions.get(id)
        if s:
            authorize(request, s)
            await remove(id)

    @app.post("/v1/sessions/{id}/interrupt")
    async def interrupt(id: str, request: Request):
        s = get(id)
        authorize(request, s)
        await s.interrupt()
        return {"epoch": s.epoch}

    @app.get("/v1/sessions/{id}/portrait")
    async def portrait(id: str, request: Request):
        s = get(id)
        authorize(request, s, True)
        if s.timeline.background:
            data = await asyncio.to_thread(lambda: jpeg(s.timeline.render(0)))
            return Response(
                base64.b64decode(data),
                media_type="image/jpeg",
                headers={"Cache-Control": "no-store"},
            )
        return FileResponse(s.image, headers={"Cache-Control": "no-store"})

    @app.get("/v1/sessions/{id}/ice")
    async def ice(id: str, request: Request):
        s = get(id)
        authorize(request, s, True)
        return {"iceServers": settings.ice_servers}

    @app.post("/v1/sessions/{id}/offer")
    async def offer(id: str, request: Request):
        s = get(id)
        authorize(request, s, True)
        body = await request.json()
        if s.pc or s.native_sink or s.socket_sink:
            raise HTTPException(409, "This session already has a playback destination")
        if len(body.get("sdp", "")) > 65536 or body.get("type") != "offer":
            raise HTTPException(422, "Invalid SDP offer")
        pc = RTCPeerConnection(
            RTCConfiguration(iceServers=[RTCIceServer(**x) for x in settings.ice_servers])
        )
        s.pc = pc
        # RTP timestamps restart at zero on the new peer.
        s.timeline.origin = None
        pc.addTrack(AudioTrack(s.timeline, ready=s.viewer_ready))
        pc.addTrack(VideoTrack(s.timeline))
        last_activity = time.monotonic()
        closing = False
        receives_pings = False

        async def disconnect():
            nonlocal closing
            if closing or s.pc is not pc:
                return
            closing = True
            if clock_task is not asyncio.current_task():
                clock_task.cancel()
            s.channel = None
            try:
                await s.viewer_disconnected()
                if pc.connectionState != "closed":
                    await pc.close()
            finally:
                s.pc = None

        async def clock():
            while not closing and pc.connectionState not in {"closed", "failed"}:
                await asyncio.sleep(0.1)
                channel_open = s.channel and s.channel.readyState == "open"
                if (receives_pings or not channel_open) and time.monotonic() - last_activity > 35:
                    await disconnect()
                    return
                if s.channel and s.channel.readyState == "open":
                    s.channel.send(
                        json.dumps({"type": "clock", "epoch": s.epoch, "samples": s.timeline.sent})
                    )

        clock_task = asyncio.create_task(clock())

        @pc.on("datachannel")
        def channel(ch):
            if closing or s.channel:
                return
            s.channel = ch

            @ch.on("close")
            async def channel_closed():
                await disconnect()

            @ch.on("message")
            def message(raw):
                nonlocal last_activity, receives_pings
                if closing or s.closed:
                    return
                try:
                    event = json.loads(raw)
                    if not isinstance(event, dict):
                        return
                    last_activity = time.monotonic()
                    if event.get("type") == "ready":
                        s.viewer_ready.set()
                        s.emit({"type": "viewer_ready"})
                    elif event.get("type") == "played":
                        s.playback(event["samples"], event["epoch"])
                    elif event.get("type") == "ping":
                        receives_pings = True
                        s.touch()
                except (ValueError, KeyError, TypeError):
                    pass

        @pc.on("connectionstatechange")
        async def state():
            if pc.connectionState in {"failed", "closed"}:
                await disconnect()

        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=body["sdp"], type="offer"))
            await pc.setLocalDescription(await pc.createAnswer())
            return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
        except (Exception, asyncio.CancelledError):
            await disconnect()
            raise

    @app.websocket("/v1/sessions/{id}/playback")
    async def playback(ws: WebSocket, id: str):
        await ws.accept()
        sink = None
        sender = None
        s = None
        try:
            s = get(id)
            hello = await asyncio.wait_for(ws.receive_json(), 10)
            if not isinstance(hello, dict):
                raise ValueError("Expected a playback token")
            token = hello.get("token", "")
            if (
                not isinstance(token, str)
                or not secrets.compare_digest(token, s.viewer_token)
                or time.time() > s.token_expires
            ):
                await ws.close(code=4401, reason="Playback credentials expired or invalid")
                return
            if s.pc or s.native_sink or s.socket_sink:
                await ws.close(code=4409, reason="Session already has a playback destination")
                return
            # No await between the ownership check and reservation.
            sink = s.socket_sink = SocketPlayback(s, ws)
            sender = asyncio.create_task(sink.send())
            while not s.closed:
                event = await asyncio.wait_for(ws.receive_json(), 35)
                if not isinstance(event, dict):
                    raise ValueError("Expected a playback event")
                s.touch()
                if event.get("type") == "ready":
                    s.viewer_ready.set()
                    # Resuming a suspended AudioContext may have discarded idle
                    # pictures without acknowledgments; reopen its bounded window.
                    sink.acknowledge_idle(sink.idle_sent, s.epoch)
                    sink.emit({"type": "playback_ready", "epoch": s.epoch})
                    s.emit({"type": "viewer_ready"})
                elif event.get("type") == "played":
                    samples = event.get("samples")
                    if type(samples) is int and samples >= 0:
                        s.playback(samples, event.get("epoch"))
                elif event.get("type") == "idle_played":
                    sink.acknowledge_idle(event.get("sequence"), event.get("epoch"))
                elif event.get("type") == "ping":
                    sink.emit({"type": "pong"})
                elif event.get("type") == "playback_stats" and event.get("epoch") == s.epoch:
                    buffer_ms, underruns = event.get("buffer_ms"), event.get("underruns")
                    if type(buffer_ms) is int and type(underruns) is int:
                        s.metrics["playback_buffer_seconds"] = max(0, min(2000, buffer_ms)) / 1000
                        s.metrics["playback_underruns"] = max(
                            s.metrics.get("playback_underruns", 0), min(1000000, underruns)
                        )
        except (WebSocketDisconnect, RuntimeError):
            pass
        except HTTPException:
            with contextlib.suppress(RuntimeError):
                await ws.close(code=4404, reason="Avatar session ended")
        except asyncio.TimeoutError:
            with contextlib.suppress(RuntimeError):
                await ws.close(code=1011, reason="Playback timed out")
        except (ValueError, TypeError):
            with contextlib.suppress(RuntimeError):
                await ws.close(code=4400, reason="Invalid or inactive playback connection")
        finally:
            if sender:
                sender.cancel()
                with contextlib.suppress(asyncio.CancelledError, RuntimeError, WebSocketDisconnect):
                    await sender
            if sink and s.socket_sink is sink:
                s.socket_sink = None
                await s.viewer_disconnected()

    @app.websocket("/v1/sessions/{id}/audio")
    async def audio(ws: WebSocket, id: str):
        await ws.accept()
        s = sessions.get(id)
        try:
            auth = await asyncio.wait_for(ws.receive_json(), 5)
            if (
                not s
                or s.closed
                or not secrets.compare_digest(auth.get("token", ""), s.publisher_token)
            ):
                await ws.close(4401)
                return
            if s.publisher_connected:
                await ws.close(4409)
                return
            s.publisher_connected = True
            s.touch()

            async def output():
                while True:
                    await ws.send_json(await s.events.get())

            sender = asyncio.create_task(output())
            s.emit({"type": "ready", "viewer_ready": s.viewer_ready.is_set()})
            pending = set()

            async def finish(event):
                try:
                    target, epoch = await s.end_turn()
                    if event.get("drain", True):
                        await s.drain(target, epoch)
                    s.emit({"type": "ack", "id": event["id"], "target_samples": target})
                except Exception as exc:
                    s.emit(
                        {
                            "type": "error",
                            "id": event["id"],
                            "code": "playback",
                            "message": str(exc),
                        }
                    )

            try:
                while True:
                    event = await ws.receive_json()
                    s.touch()
                    kind = event.get("type")
                    try:
                        if kind == "audio":
                            if event.get("epoch", s.epoch) != s.epoch:
                                s.emit({"type": "ack", "id": event.get("id"), "discarded": True})
                                continue
                            if len(event.get("data", "")) > 90000:
                                raise ValueError("Audio packet too large")
                            await s.push(
                                base64.b64decode(event["data"], validate=True),
                                event.get("format", {}),
                            )
                        elif kind == "end_turn":
                            if pending:
                                raise ValueError("A turn is already ending")
                            task = asyncio.create_task(finish(event))
                            pending.add(task)
                            task.add_done_callback(pending.discard)
                            continue
                        elif kind == "interrupt":
                            await s.interrupt()
                        elif kind == "ping":
                            pass
                        else:
                            raise ValueError("Unknown message type")
                        s.emit({"type": "ack", "id": event.get("id")})
                    except (ValueError, KeyError, RuntimeError) as exc:
                        s.emit(
                            {
                                "type": "error",
                                "id": event.get("id"),
                                "code": "request",
                                "message": str(exc),
                            }
                        )
            finally:
                # Disconnect cancellation must not abandon tasks or worker ownership.
                with CancelScope(shield=True):
                    sender.cancel()
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(sender, *pending, return_exceptions=True)
                    s.publisher_connected = False
                    await remove(id)
        except (WebSocketDisconnect, asyncio.TimeoutError):
            pass

    @app.post("/v1/sessions/{id}/file")
    async def file(id: str, request: Request, audio: UploadFile = File(...)):
        s = get(id)
        authorize(request, s)
        try:
            await asyncio.wait_for(s.viewer_ready.wait(), 60)
        except asyncio.TimeoutError:
            raise HTTPException(408, "Connect a playback destination before uploading audio")
        data = await audio.read(64 * 1024 * 1024 + 1)
        if len(data) > 64 * 1024 * 1024:
            raise HTTPException(413, "Audio file limit is 64 MiB")
        try:
            container = av.open(io.BytesIO(data))
            resampler = av.AudioResampler(format="s16", layout="mono", rate=48000)
            total = 0
            for frame in container.decode(audio=0):
                for out in resampler.resample(frame):
                    samples = out.to_ndarray().reshape(-1)
                    total += len(samples)
                    if total > 48000 * 600:
                        raise ValueError("Audio file limit is ten minutes")
                    for start in range(0, len(samples), 4800):
                        await s.push(
                            samples[start : start + 4800].tobytes(), {"sample_rate": 48000}
                        )
            for out in resampler.resample(None):
                await s.push(out.to_ndarray().tobytes(), {"sample_rate": 48000})
            container.close()
        except (av.error.FFmpegError, ValueError) as exc:
            raise HTTPException(422, "Invalid or oversized audio file") from exc
        return {"samples": total}

    @app.post("/v1/sessions/{id}/livekit")
    async def attach_livekit(id: str, request: Request):
        s = get(id)
        authorize(request, s)
        body = await request.json()
        if s.pc or s.native_sink or s.socket_sink:
            raise HTTPException(409, "Session already has a playback destination")
        try:
            from .livekit import LiveKitSink
        except ImportError as exc:
            raise HTTPException(503, "Install the server LiveKit extra") from exc
        if not all(
            isinstance(body.get(k), str) and body[k] for k in ("url", "token", "sender_identity")
        ):
            raise HTTPException(422, "url, token and sender_identity are required")
        s.native_sink = LiveKitSink(s)
        try:
            await s.native_sink.start(body["url"], body["token"], body["sender_identity"])
        except Exception:
            await s.native_sink.close()
            s.native_sink = None
            raise HTTPException(502, "Could not connect avatar worker to LiveKit")
        return {"ready": True}

    @app.websocket("/v1/sessions/{id}/demo/{provider}")
    async def demo(ws: WebSocket, id: str, provider: str):
        from .demo import run_demo

        await run_demo(ws, sessions.get(id), provider, remove)

    if STATIC.exists():
        # uv may install package assets as symlinks into its cache.
        app.mount("/static", StaticFiles(directory=STATIC, follow_symlink=True), name="static")

        @app.get("/")
        async def index():
            return FileResponse(STATIC / "index.html")

        @app.get("/view")
        async def view():
            return FileResponse(STATIC / "view.html")

    return app
