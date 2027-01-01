"""Measure real browser WebSocket playback against a self-hosted OpenSpline server."""

import argparse
import asyncio
import contextlib
import math
from importlib.metadata import version

from openspline import Openspline
from openspline_server.benchmark import (
    SAMPLE_RATE,
    audio_blocks,
    audio_fixture,
    describe_inputs,
    output_report,
)

PACKET_SAMPLES = SAMPLE_RATE // 10
ATTACH_PLAYER = """
async descriptor => {
  const {AvatarConnection} = await import('/static/browser/index.js');
  const video = document.createElement('video');
  document.body.append(video);
  const connection = new AvatarConnection({...descriptor, url: location.origin, transport: 'websocket'}, video);
  const report = window.playbackBenchmark = {
    packets: 0, firstMediaMs: null, interruptions: {}, reconnects: 0, error: null
  };
  connection.addEventListener('media', () => {
    report.packets++;
    report.firstMediaMs ??= performance.now();
  });
  connection.addEventListener('event', ({detail}) => {
    if (detail.type === 'interrupted') report.interruptions[detail.epoch] = performance.now();
  });
  connection.addEventListener('statechange', ({detail}) => {
    if (detail === 'reconnecting') report.reconnects++;
  });
  connection.addEventListener('error', ({detail}) => { report.error = String(detail); });
  await connection.connect();
}
"""


async def paced_packets(pcm, seconds):
    clock = asyncio.get_running_loop()
    start = clock.time()
    blocks = audio_blocks(pcm, PACKET_SAMPLES)
    for offset in range(0, seconds * SAMPLE_RATE, PACKET_SAMPLES):
        await asyncio.sleep(max(0, start + offset / SAMPLE_RATE - clock.time()))
        yield next(blocks).tobytes()


async def playback_stats(avatar):
    # The player reports once per second. Allow the last completed turn's stats to arrive.
    await asyncio.sleep(1.1)
    for _ in range(30):
        response = await avatar.http.get(
            f"/v1/sessions/{avatar.id}", headers={"Authorization": f"Bearer {avatar.token}"}
        )
        response.raise_for_status()
        metrics = response.json()["metrics"]
        if "playback_underruns" in metrics:
            return metrics
        await asyncio.sleep(0.1)
    raise RuntimeError("The browser did not report playback stats")


async def measure_interruption(avatar, page, pcm, seconds):
    packets = await page.evaluate("playbackBenchmark.packets")

    async def feed():
        async for packet in paced_packets(pcm, seconds):
            await avatar.send_audio(packet, sample_rate=SAMPLE_RATE)

    sending = asyncio.create_task(feed())
    try:
        await page.wait_for_function("count => playbackBenchmark.packets > count", arg=packets)
    finally:
        sending.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sending

    started = await page.evaluate("performance.now()")
    await avatar.interrupt()
    observed = await page.wait_for_function(
        "epoch => playbackBenchmark.interruptions[epoch]", arg=avatar.epoch
    )
    return (await observed.json_value() - started) / 1000


async def run(args):
    if args.turns < 1 or args.turn_seconds < 2 or args.interruptions < 1:
        raise ValueError("Use positive turn and interruption counts and at least two seconds per turn")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise ValueError("--timeout must be finite and positive")
    pcm = audio_fixture(args.audio)
    inputs = describe_inputs(args.portrait, pcm, args.audio)
    client = Openspline(url=args.url, timeout=args.timeout, viewer_timeout=args.timeout)
    if client.config.api_key:
        raise ValueError("Unset OPENSPLINE_API_KEY to benchmark a self-hosted server")

    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        browser_version = browser.version
        try:
            page = await browser.new_page()
            page.set_default_timeout(args.timeout * 1000)
            await page.goto(client.url + "/view")
            async with client.avatar(args.portrait, quality=args.quality) as avatar:
                ready = await avatar.http.get("/readyz")
                ready.raise_for_status()
                server = ready.json()
                await page.evaluate(ATTACH_PLAYER, avatar.session)
                await avatar.wait_for_viewer()
                first_audio = await page.evaluate("performance.now()")
                for _ in range(args.turns):
                    await avatar.stream(paced_packets(pcm, args.turn_seconds), sample_rate=SAMPLE_RATE)
                first_media = await page.evaluate("playbackBenchmark.firstMediaMs")
                if first_media is None:
                    raise RuntimeError("No generated media reached the viewer")
                stats = await playback_stats(avatar)
                interruptions = [
                    await measure_interruption(avatar, page, pcm, args.turn_seconds)
                    for _ in range(args.interruptions)
                ]
                browser_result = await page.evaluate("playbackBenchmark")
                if browser_result["error"] or browser_result["reconnects"]:
                    raise RuntimeError("The viewer lost its connection during the benchmark")
        finally:
            await browser.close()

    output_report(
        {
            "schema_version": 1,
            "benchmark": "browser-websocket-playback",
            "backend": server["backend"],
            "quality": args.quality,
            "worker_configuration": [
                {
                    "id": worker["id"],
                    "devices": worker["devices"],
                    "inference_ranks": worker["inference_ranks"],
                }
                for worker in server["workers"]
                if worker["quality"] == args.quality
            ],
            "inputs": inputs,
            "playwright_version": version("playwright"),
            "browser_version": browser_version,
            "turns": args.turns,
            "turn_audio_seconds": args.turn_seconds,
            "time_to_first_media_packet_seconds": (first_media - first_audio) / 1000,
            "playback_underruns": stats["playback_underruns"],
            "interruption_latency_seconds": interruptions,
        },
        args.output,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:7860")
    parser.add_argument("--portrait", required=True)
    parser.add_argument("--audio", help="Mono 16 kHz PCM16 WAV file (default: deterministic tone)")
    parser.add_argument("--quality", choices=["low", "high"], default="low")
    parser.add_argument("--turns", type=int, default=3)
    parser.add_argument("--turn-seconds", type=int, default=6)
    parser.add_argument("--interruptions", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--output")
    try:
        asyncio.run(run(parser.parse_args()))
    except ValueError as error:
        parser.error(str(error))
