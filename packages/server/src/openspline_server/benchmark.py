"""Reproducible engine benchmark and shared playback fixtures."""

import asyncio
import csv
import hashlib
import json
import math
import os
import platform
import subprocess
import time
import wave
from pathlib import Path

import numpy as np

from . import __version__
from .config import Settings, WorkerConfig
from .hardware import list_gpus

SAMPLE_RATE = 16000
GPU_SAMPLE_INTERVAL = 0.25


def audio_fixture(path=None):
    if path is None:
        time_axis = np.arange(SAMPLE_RATE) / SAMPLE_RATE
        return np.rint(3276 * np.sin(2 * np.pi * 180 * time_axis)).astype("<i2")
    with wave.open(str(path), "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, SAMPLE_RATE):
            raise ValueError("Benchmark audio must be a mono 16 kHz PCM16 WAV file")
        pcm = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2")
    if not len(pcm):
        raise ValueError("Benchmark audio is empty")
    return pcm


def audio_blocks(pcm, block_samples):
    indices = np.arange(block_samples)
    offset = 0
    while True:
        yield pcm[(indices + offset) % len(pcm)]
        offset = (offset + block_samples) % len(pcm)


def describe_inputs(portrait, pcm, audio):
    return {
        "portrait": Path(portrait).name,
        "portrait_sha256": hashlib.sha256(Path(portrait).read_bytes()).hexdigest(),
        "audio": Path(audio).name if audio else "180Hz-tone",
        "audio_pcm_sha256": hashlib.sha256(pcm.tobytes()).hexdigest(),
        "audio_sample_rate": SAMPLE_RATE,
        "audio_samples": len(pcm),
    }


def output_report(report, output=None):
    result = json.dumps(report, indent=2, allow_nan=False)
    if output:
        Path(output).write_text(result + "\n", encoding="utf-8")
    print(result)


def read_gpu_samples():
    result = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=uuid,driver_version,memory.used,utilization.gpu",
            "--format=csv,noheader,nounits",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return {
        uuid: (driver, int(memory) if memory.isdecimal() else None, int(util) if util.isdecimal() else None)
        for uuid, driver, memory, util in (
            [value.strip() for value in row] for row in csv.reader(result.stdout.splitlines())
        )
    }


async def sample_gpus(devices, done, measuring):
    try:
        inventory = {gpu["id"]: gpu for gpu in await asyncio.to_thread(list_gpus)}
        selected = [inventory[device] for device in devices]
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        return {"error": "Could not identify the configured GPUs with nvidia-smi", "devices": []}

    metrics = [
        {
            "ordinal": gpu["id"],
            "name": gpu["name"],
            "driver": None,
            "total_vram_mib": gpu["memory_total_mb"],
            "peak_used_vram_mib": None,
            "memory_samples": 0,
            "mean_utilization_percent": None,
            "utilization_samples": 0,
        }
        for gpu in selected
    ]
    failures = 0
    while True:
        steady_state = measuring.is_set()
        try:
            samples = await asyncio.to_thread(read_gpu_samples)
        except (OSError, ValueError, subprocess.SubprocessError):
            samples = {}
            failures += 1
        for gpu, metric in zip(selected, metrics):
            sample = samples.get(gpu["uuid"])
            if sample is None:
                continue
            driver, memory, utilization = sample
            metric["driver"] = driver
            if memory is not None:
                metric["peak_used_vram_mib"] = max(metric["peak_used_vram_mib"] or 0, memory)
                metric["memory_samples"] += 1
            if utilization is not None and steady_state:
                count = metric["utilization_samples"] + 1
                previous = metric["mean_utilization_percent"] or 0
                metric["mean_utilization_percent"] = previous + (utilization - previous) / count
                metric["utilization_samples"] = count
        if done.is_set():
            return {
                "method": "nvidia-smi",
                "sample_interval_seconds": GPU_SAMPLE_INTERVAL,
                "failed_queries": failures,
                "devices": metrics,
            }
        try:
            await asyncio.wait_for(done.wait(), GPU_SAMPLE_INTERVAL)
        except asyncio.TimeoutError:
            pass


def model_revisions(settings):
    root = Path(settings.model_dir).parent
    manifest = root / "manifest.json"
    if (Path(settings.model_dir).name, Path(settings.audio_model_dir)) != ("avatar", root / "audio"):
        return None
    try:
        return json.loads(manifest.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


async def benchmark(args):
    from .worker import Worker

    if not math.isfinite(args.seconds) or args.seconds <= 0:
        raise ValueError("--seconds must be finite and positive")
    if args.blocks is not None and args.blocks < 1:
        raise ValueError("--blocks must be positive")
    if args.warmup_blocks < 0:
        raise ValueError("--warmup-blocks must be nonnegative")

    pcm = audio_fixture(args.audio)
    inputs = describe_inputs(args.portrait, pcm, args.audio)
    settings = Settings(
        workers=[WorkerConfig("benchmark", args.quality, tuple(args.devices))], backend=args.backend
    )
    worker = Worker(settings.workers[0], settings)
    done, measuring = asyncio.Event(), asyncio.Event()
    telemetry = (
        asyncio.create_task(sample_gpus(args.devices, done, measuring)) if args.backend == "gpu" else None
    )
    start = time.perf_counter()
    try:
        await worker.start()
        load_seconds = time.perf_counter() - start
        if not worker.ready:
            raise RuntimeError(worker.error)
        start = time.perf_counter()
        await worker.call("prepare", str(Path(args.portrait).resolve()), 0)
        prepare_seconds = time.perf_counter() - start

        block_samples = worker.info["chunk_samples"]
        block_seconds = block_samples / SAMPLE_RATE
        history = np.zeros(worker.info["cache_samples"], dtype=np.float32)
        blocks = audio_blocks(pcm, block_samples)

        async def infer_block():
            history[:-block_samples] = history[block_samples:]
            history[-block_samples:] = next(blocks) / 32768.0
            start = time.perf_counter()
            frames, inference_seconds = await worker.call("infer", history)
            request_seconds = time.perf_counter() - start
            if args.paced:
                await asyncio.sleep(max(0, block_seconds - request_seconds))
            return frames, inference_seconds, request_seconds

        first = None
        for _ in range(args.warmup_blocks):
            block = await infer_block()
            if first is None:
                first = block[1:]
        durations, frame_count = [], 0
        measuring.set()
        deadline = time.monotonic() + args.seconds
        while True:
            frames, inference_seconds, request_seconds = await infer_block()
            if first is None:
                first = inference_seconds, request_seconds
            durations.append(inference_seconds)
            frame_count += len(frames)
            if args.blocks is not None:
                if len(durations) >= args.blocks:
                    break
            elif time.monotonic() >= deadline:
                break
        measuring.clear()
        worker_devices = await worker.call("benchmark_devices") if args.backend == "gpu" else []
        done.set()
        report = {
            "schema_version": 1,
            "benchmark": "engine",
            "backend": args.backend,
            "quality": args.quality,
            "inputs": inputs,
            "models": model_revisions(settings) if args.backend == "gpu" else None,
            "server_version": __version__,
            "platform": platform.platform(),
            "worker_count": 1,
            "active_sessions_per_worker": 1,
            "devices": args.devices,
            "worker_devices": worker_devices,
            "gpu_telemetry": await telemetry if telemetry is not None else None,
            "seed": 0,
            "paced": args.paced,
            "compiled": args.backend == "gpu" and os.getenv("OPENSPLINE_COMPILE", "0") == "1",
            "warmup_blocks": args.warmup_blocks,
            "load_seconds": load_seconds,
            "prepare_seconds": prepare_seconds,
            "block_audio_seconds": block_seconds,
            "blocks": len(durations),
            "frames": frame_count,
            "frame_size": [frames.shape[2], frames.shape[1]],
            "first_block_seconds": first[0],
            "time_to_first_frame_seconds": first[1],
            "inference_p50_seconds": float(np.median(durations)),
            "inference_p95_seconds": float(np.percentile(durations, 95)),
            "generated_fps": frame_count / sum(durations),
            "realtime_factor": block_seconds * len(durations) / sum(durations),
            "scope": "engine only; excludes browser playback",
        }
        report.update({key: value for key, value in worker.info.items() if key.startswith("gpu_")})
        output_report(report, args.output)
    finally:
        done.set()
        try:
            if telemetry is not None:
                await telemetry
        finally:
            await worker.stop()
