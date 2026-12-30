from __future__ import annotations

import asyncio
import base64
import json
import platform
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
import websockets

CONFIG_PATH = Path(__file__).with_name("worker.json")
MAX_AUDIO_BYTES = 8 * 1024 * 1024


def _prompt_config() -> dict[str, str]:
    print("VoxMesh Worker setup")
    print("Paste the worker token configured on your VoxMesh server.")
    server = input("VoxMesh server URL (https://...): ").strip().rstrip("/")
    token = input("Worker token: ").strip()
    voice_url = input("Local VoiceStudio API URL [http://127.0.0.1:3900]: ").strip() or "http://127.0.0.1:3900"
    voice_key = input("Local VoiceStudio API key (leave blank for local-only setup): ").strip()
    name = input(f"Device name [{socket.gethostname()}]: ").strip() or socket.gethostname()
    if not server.startswith(("https://", "http://")):
        raise SystemExit("Server URL must start with https:// or http://")
    if not token:
        raise SystemExit("Worker token cannot be empty")
    config = {"server_url": server, "worker_token": token, "voice_api_url": voice_url.rstrip("/"),
              "voice_api_key": voice_key, "device_name": name}
    CONFIG_PATH.write_text(json.dumps(config, indent=2), encoding="utf-8")
    print(f"Saved config to: {CONFIG_PATH}")
    return config


def load_config() -> dict[str, str]:
    if not CONFIG_PATH.exists():
        return _prompt_config()
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"Cannot read {CONFIG_PATH}: {exc}")
    required = ("server_url", "worker_token", "voice_api_url")
    missing = [key for key in required if not data.get(key)]
    if missing:
        raise SystemExit(f"Missing values in {CONFIG_PATH}: {', '.join(missing)}")
    return data


def detect_gpu() -> str:
    candidates = [
        (["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], "NVIDIA"),
        (["rocminfo"], "AMD ROCm"),
    ]
    for command, label in candidates:
        if not shutil.which(command[0]):
            continue
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=3, check=False)
            output = (result.stdout or result.stderr).strip().splitlines()
            if result.returncode == 0 and output:
                return (output[0] if label == "NVIDIA" else label)[:150]
        except Exception:
            pass
    return "GPU not detected (CPU or unsupported adapter)"


def worker_ws_url(server_url: str) -> str:
    parsed = urlparse(server_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunparse((scheme, parsed.netloc, "/ws/worker", "", "", ""))


def voice_headers(config: dict[str, str]) -> dict[str, str]:
    key = str(config.get("voice_api_key") or "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


async def process_job(message: dict[str, Any], config: dict[str, str]) -> dict[str, Any]:
    kind = str(message.get("kind") or "")
    payload = message.get("payload") or {}
    base = str(config["voice_api_url"]).rstrip("/")
    headers = voice_headers(config)
    timeout = httpx.Timeout(600.0, connect=15.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        health = await client.get(base + "/health", headers=headers)
        health.raise_for_status()
        if kind == "tts":
            response = await client.post(base + "/v1/audio/speech", json=payload, headers=headers)
            response.raise_for_status()
            if len(response.content) > 16 * 1024 * 1024:
                raise RuntimeError("Generated audio is larger than the 16 MiB server result limit")
            return {"ok": True, "content_type": response.headers.get("content-type", "audio/wav"),
                    "filename": "voxmesh-speech." + str(payload.get("response_format") or "wav"),
                    "data_b64": base64.b64encode(response.content).decode("ascii")}
        if kind == "clone":
            raw = base64.b64decode(str(payload.get("audio_b64") or ""), validate=True)
            if not raw or len(raw) > MAX_AUDIO_BYTES:
                raise RuntimeError("Reference audio exceeds the 8 MiB limit or is empty")
            data = {"text": str(payload["text"]), "engine": str(payload["engine"])}
            for key in ("ref_text", "language"):
                if payload.get(key):
                    data[key] = str(payload[key])
            response = await client.post(base + "/generate", data=data,
                files={"ref_audio": (str(payload.get("filename") or "reference.wav"), raw,
                                     str(payload.get("content_type") or "audio/wav"))}, headers=headers)
            response.raise_for_status()
            if len(response.content) > 16 * 1024 * 1024:
                raise RuntimeError("Generated audio exceeds 16 MiB")
            return {"ok": True, "content_type": response.headers.get("content-type", "audio/wav"),
                    "filename": "clone.wav", "data_b64": base64.b64encode(response.content).decode("ascii")}
        if kind == "transcribe":
            try:
                raw = base64.b64decode(str(payload.get("audio_b64") or ""), validate=True)
            except Exception as exc:
                raise RuntimeError("The uploaded audio payload is invalid") from exc
            if not raw or len(raw) > MAX_AUDIO_BYTES:
                raise RuntimeError("Audio size is outside the accepted range")
            filename = Path(str(payload.get("filename") or "audio.bin")).name
            mime = str(payload.get("content_type") or "application/octet-stream")
            data = {"model": str(payload.get("model") or "whisper-1")}
            if payload.get("language"):
                data["language"] = str(payload["language"])
            response = await client.post(base + "/v1/audio/transcriptions", data=data,
                                         files={"file": (filename, raw, mime)}, headers=headers)
            response.raise_for_status()
            try:
                result_json = response.json()
            except ValueError:
                result_json = {"text": response.text}
            return {"ok": True, "result_json": result_json}
    raise RuntimeError(f"Unsupported job type: {kind}")


async def run() -> None:
    config = load_config()
    server = worker_ws_url(config["server_url"])
    print(f"Connecting to: {server}")
    print(f"Local VoiceStudio API: {config['voice_api_url']}")
    delay = 3
    while True:
        try:
            async with websockets.connect(
                server, additional_headers={"Authorization": f"Bearer {config['worker_token']}"},
                ping_interval=20, ping_timeout=20, close_timeout=5, max_size=24 * 1024 * 1024,
            ) as ws:
                delay = 3
                await ws.send(json.dumps({
                    "type": "hello", "name": config.get("device_name") or socket.gethostname(),
                    "platform": f"{platform.system()} {platform.release()}",
                    "gpu": detect_gpu(), "voice_api": config["voice_api_url"],
                }))
                print("Connected. This computer is available for remote jobs.")
                async for raw in ws:
                    try:
                        message = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if message.get("type") != "job":
                        continue
                    job_id = str(message.get("job_id") or "")
                    print(f"Working on {message.get('kind')} job {job_id} ...")
                    try:
                        result = await process_job(message, config)
                    except httpx.HTTPStatusError as exc:
                        detail = exc.response.text[:350] or f"VoiceStudio API returned HTTP {exc.response.status_code}"
                        result = {"ok": False, "error": detail}
                    except Exception as exc:
                        result = {"ok": False, "error": str(exc)[:350] or exc.__class__.__name__}
                    result.update({"type": "result", "job_id": job_id})
                    await ws.send(json.dumps(result, ensure_ascii=False))
                    print("Job finished: " + ("success" if result.get("ok") else "error"))
        except KeyboardInterrupt:
            print("Worker stopped.")
            return
        except Exception as exc:
            print(f"Connection lost: {exc}")
            print(f"Retrying in {delay} seconds...")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("Worker stopped.")
