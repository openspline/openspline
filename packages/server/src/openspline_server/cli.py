import argparse
import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

from .config import Settings

MODEL_REPO = "Soul-AILab/SoulX-FlashHead-1_3B"
AUDIO_REPO = "facebook/wav2vec2-base-960h"
MODEL_REVISION = "59119b6c681230c3eeee157e224ae1941746711e"
AUDIO_REVISION = "22aad52d435eb6dbaf354bdad9b0da84ce7d6156"


def download(args):
    from huggingface_hub import HfApi, constants, snapshot_download

    if constants.HF_HUB_ENABLE_HF_TRANSFER:
        try:
            importlib.import_module("hf_transfer")
        except ImportError:
            # A shell or .env can enable an accelerator absent from our private venv.
            # Hub caches this flag at import time, so update both it and child processes.
            os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "0"
            constants.HF_HUB_ENABLE_HF_TRANSFER = False
            print("Optional download accelerator unavailable; using the standard downloader.")

    root = Path(args.directory)
    root.mkdir(parents=True, exist_ok=True)
    profiles = ["low", "high"] if args.quality == "all" else [args.quality]
    patterns = ["*.json"]
    if "low" in profiles:
        patterns += ["Model_Lite/*", "VAE_LTX/*"]
    if "high" in profiles:
        patterns += ["Model_Pro/*", "VAE_Wan/*"]
    manifest = {}
    for name, repo, allow in [
        ("avatar", MODEL_REPO, patterns),
        (
            "audio",
            AUDIO_REPO,
            ["config.json", "preprocessor_config.json", "model.safetensors", "pytorch_model.bin"],
        ),
    ]:
        revision = (
            HfApi()
            .model_info(
                repo,
                revision=(args.revision or MODEL_REVISION) if name == "avatar" else AUDIO_REVISION,
            )
            .sha
        )
        snapshot_download(repo, revision=revision, allow_patterns=allow, local_dir=root / name)
        manifest[name] = {"repository": repo, "revision": revision}
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Models ready in {root}. Revisions recorded in manifest.json.")


def doctor(args):
    result = {
        "python": os.sys.version.split()[0],
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "modules": {
            n: importlib.util.find_spec(n) is not None
            for n in ["torch", "diffusers", "transformers", "aiortc"]
        },
    }
    if shutil.which("nvidia-smi"):
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.total,memory.free",
                "--format=csv,noheader",
            ],
            capture_output=True,
            text=True,
        )
        result["gpus"] = proc.stdout.strip().splitlines()
    else:
        result["gpus"] = []
    settings = Settings.from_file(args.config)
    result["models_present"] = all(
        Path(p).is_dir() for p in [settings.model_dir, settings.audio_model_dir]
    )
    print(json.dumps(result, indent=2))


def main():
    parser = argparse.ArgumentParser(prog="openspline")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--config")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=7860)
    serve.add_argument("--backend", choices=["gpu", "test"], default="gpu")
    serve.add_argument("--dev", action="store_true")
    models = sub.add_parser("models")
    models.add_argument("--directory", default="models")
    models.add_argument("--quality", choices=["low", "high", "all"], default="low")
    models.add_argument("--revision")
    check = sub.add_parser("doctor")
    check.add_argument("--config")
    bench = sub.add_parser("benchmark")
    bench.add_argument("--portrait", required=True)
    bench.add_argument("--audio", help="Mono 16 kHz PCM16 WAV file (default: deterministic tone)")
    bench.add_argument("--quality", choices=["low", "high"], default="low")
    bench.add_argument("--devices", nargs="+", type=int, default=[0])
    limits = bench.add_mutually_exclusive_group()
    limits.add_argument("--seconds", type=float, default=60)
    limits.add_argument("--blocks", type=int, help="Measure a fixed number of inference blocks")
    bench.add_argument("--warmup-blocks", type=int, default=0)
    bench.add_argument("--paced", action="store_true")
    bench.add_argument("--output")
    bench.add_argument("--backend", choices=["gpu", "test"], default="gpu")
    args = parser.parse_args()
    if args.command == "models":
        download(args)
    elif args.command == "doctor":
        doctor(args)
    elif args.command == "benchmark":
        from .benchmark import benchmark

        try:
            asyncio.run(benchmark(args))
        except ValueError as exc:
            bench.error(str(exc))
    else:
        from .warmup import WarmupSpan

        with WarmupSpan("server_imports", component="server"):
            import uvicorn

            from .app import create_app

        settings = Settings.from_file(args.config, backend=args.backend)
        if args.backend == "test":
            print("TEST BACKEND: static portraits, no avatar inference.")
        uvicorn.run(create_app(settings), host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
