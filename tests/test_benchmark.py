import asyncio
import json
import wave
from types import SimpleNamespace

import numpy as np
from openspline_server import benchmark as bench
from openspline_server import worker as worker_module


def test_benchmark_audio_fixture_and_loop(tmp_path):
    path = tmp_path / "fixture.wav"
    original = np.array([1, -2, 3], dtype="<i2")
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, bench.SAMPLE_RATE, 0, "NONE", "not compressed"))
        output.writeframes(original.tobytes())

    samples = bench.audio_fixture(path)
    np.testing.assert_array_equal(samples, original)
    blocks = bench.audio_blocks(samples, 2)
    assert [next(blocks).tolist() for _ in range(3)] == [[1, -2], [3, 1], [-2, 3]]
    np.testing.assert_array_equal(bench.audio_fixture(), bench.audio_fixture())


async def test_engine_report_uses_fixed_warmup_and_measurement_blocks(tmp_path, monkeypatch, capsys):
    histories, lifecycle = [], []

    class Worker:
        ready = True
        info = {"cache_samples": 8, "chunk_samples": 4}

        def __init__(self, config, settings):
            assert config.quality == "high" and settings.backend == "test"

        async def start(self):
            lifecycle.append("start")

        async def call(self, op, *args):
            if op == "prepare":
                assert args[1] == 0
                return
            assert op == "infer"
            histories.append(args[0].copy())
            return np.zeros((2, 8, 8, 3), dtype=np.uint8), 0.25

        async def stop(self):
            lifecycle.append("stop")

    monkeypatch.setattr(worker_module, "Worker", Worker)
    portrait = tmp_path / "portrait.jpg"
    portrait.write_bytes(b"portrait fixture")
    output = tmp_path / "benchmark.json"
    await bench.benchmark(
        SimpleNamespace(
            seconds=60, blocks=3, warmup_blocks=2, audio=None, portrait=portrait,
            quality="high", backend="test", devices=[0], paced=False, output=output,
        )
    )

    result = json.loads(output.read_text())
    assert result == json.loads(capsys.readouterr().out)
    assert lifecycle == ["start", "stop"]
    assert result["blocks"] == 3 and result["warmup_blocks"] == 2 and len(histories) == 5
    assert result["frames"] == 6 and result["generated_fps"] == 8
    assert result["first_block_seconds"] == result["inference_p95_seconds"] == 0.25
    assert result["time_to_first_frame_seconds"] >= 0
    assert result["gpu_telemetry"] is None
    np.testing.assert_allclose(histories[-1], bench.audio_fixture()[12:20] / 32768.0)


async def test_gpu_telemetry_maps_selected_devices_and_preserves_unsupported_values(monkeypatch):
    monkeypatch.setattr(
        bench,
        "list_gpus",
        lambda: [
            {"id": 0, "uuid": "GPU-a", "name": "First GPU", "memory_total_mb": 20000},
            {"id": 1, "uuid": "GPU-b", "name": "Second GPU", "memory_total_mb": 40000},
        ],
    )
    monkeypatch.setattr(
        bench,
        "read_gpu_samples",
        lambda: {"GPU-a": ("580.1", 2024, None), "GPU-b": ("580.1", 4096, 82)},
    )
    done, measuring = asyncio.Event(), asyncio.Event()
    measuring.set()
    done.set()
    report = await bench.sample_gpus([1, 0], done, measuring)
    second, first = report["devices"]
    assert second["ordinal"] == 1
    assert second["peak_used_vram_mib"] == 4096
    assert second["mean_utilization_percent"] == 82
    assert first["ordinal"] == 0
    assert first["peak_used_vram_mib"] == 2024
    assert first["mean_utilization_percent"] is None
