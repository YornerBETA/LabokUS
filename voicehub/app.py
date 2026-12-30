from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import os
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

APP_DIR = Path(__file__).resolve().parent
INDEX_FILE = APP_DIR / "static" / "index.html"
ADMIN_TOKEN = os.getenv("HUB_ADMIN_TOKEN", "")
WORKER_TOKEN = os.getenv("HUB_WORKER_TOKEN", "")
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024
JOB_TTL_SECONDS = 60 * 60

app = FastAPI(title="VoxMesh Hub", version="0.1.0", docs_url="/api/docs", redoc_url=None)

# Free Render instances have ephemeral storage and may sleep. Only short-lived
# job metadata/results are kept in memory.
workers: dict[str, dict[str, Any]] = {}
jobs: dict[str, dict[str, Any]] = {}
pending_jobs: deque[str] = deque()
dispatch_lock = asyncio.Lock()


def _same_secret(value: str | None, expected: str) -> bool:
    return bool(value and expected and hmac.compare_digest(value, expected))


def require_admin(authorization: str | None = Header(default=None)) -> None:
    if not _same_secret(authorization, f"Bearer {ADMIN_TOKEN}"):
        raise HTTPException(status_code=401, detail="Admin token required")


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": job["id"], "kind": job["kind"], "status": job["status"],
        "created_at": job["created_at"], "updated_at": job["updated_at"],
        "worker_id": job.get("worker_id"), "worker_name": job.get("worker_name"),
        "error": job.get("error"), "filename": job.get("filename"),
        "content_type": job.get("content_type"),
        "output_size": len(job.get("result_bytes") or b""),
        "result_json": job.get("result_json"),
    }


def _cleanup_expired() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
    expired = [jid for jid, job in jobs.items()
               if job["updated_at"] < cutoff and job["status"] in {"succeeded", "failed"}]
    for jid in expired:
        jobs.pop(jid, None)


async def _dispatch_pending() -> None:
    async with dispatch_lock:
        idle = [w for w in workers.values() if w.get("connected") and not w.get("current_job")]
        while idle and pending_jobs:
            jid = pending_jobs.popleft()
            job = jobs.get(jid)
            if not job or job["status"] != "pending":
                continue
            worker = idle.pop(0)
            worker["current_job"] = jid
            job["status"] = "running"
            job["worker_id"] = worker["id"]
            job["worker_name"] = worker["name"]
            job["updated_at"] = time.time()
            await worker["queue"].put({
                "type": "job", "job_id": jid, "kind": job["kind"], "payload": job["payload"]
            })


async def _create_job(kind: str, payload: dict[str, Any], filename: str | None = None) -> dict[str, Any]:
    _cleanup_expired()
    jid = uuid.uuid4().hex[:12]
    now = time.time()
    jobs[jid] = {
        "id": jid, "kind": kind, "status": "pending", "payload": payload,
        "created_at": now, "updated_at": now, "worker_id": None, "worker_name": None,
        "error": None, "filename": filename, "content_type": None,
        "result_bytes": None, "result_json": None, "attempts": 0,
    }
    pending_jobs.append(jid)
    await _dispatch_pending()
    return _public_job(jobs[jid])


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "voxmesh-hub"}


@app.get("/")
async def home() -> FileResponse:
    return FileResponse(INDEX_FILE)


@app.get("/api/state", dependencies=[Depends(require_admin)])
async def state() -> dict[str, Any]:
    _cleanup_expired()
    online = []
    for worker in workers.values():
        if worker.get("connected"):
            online.append({
                "id": worker["id"], "name": worker["name"],
                "platform": worker.get("platform", ""), "gpu": worker.get("gpu", "Not reported"),
                "voice_api": worker.get("voice_api", "http://127.0.0.1:3900"),
                "busy": bool(worker.get("current_job")), "current_job": worker.get("current_job"),
                "connected_at": worker.get("connected_at"),
            })
    recent = sorted(jobs.values(), key=lambda j: j["created_at"], reverse=True)[:30]
    return {"workers": online, "jobs": [_public_job(j) for j in recent],
            "limits": {"upload_bytes": MAX_UPLOAD_BYTES, "result_bytes": MAX_RESULT_BYTES}}


class TTSRequest(BaseModel):
    input: str = Field(min_length=1, max_length=10000)
    model: str = Field(default="tts-1", min_length=1, max_length=160)
    voice: str = Field(default="alloy", min_length=1, max_length=160)
    response_format: str = Field(default="wav", pattern="^(wav|mp3|flac|opus|aac|pcm)$")
    speed: float = Field(default=1.0, ge=0.25, le=4.0)


@app.post("/api/jobs/tts", dependencies=[Depends(require_admin)])
async def create_tts_job(body: TTSRequest) -> dict[str, Any]:
    return await _create_job("tts", body.model_dump())


@app.post("/api/jobs/transcribe", dependencies=[Depends(require_admin)])
async def create_transcription_job(
    file: UploadFile = File(...), model: str = Form("whisper-1"), language: str = Form("")
) -> dict[str, Any]:
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="The uploaded file is empty")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Audio file is larger than 8 MiB")
    payload = {
        "filename": Path(file.filename or "audio.bin").name,
        "content_type": file.content_type or "application/octet-stream",
        "audio_b64": base64.b64encode(raw).decode("ascii"),
        "model": model[:160], "language": language[:20],
    }
    return await _create_job("transcribe", payload, payload["filename"])


@app.post("/api/jobs/clone", dependencies=[Depends(require_admin)])
async def create_clone_job(
    file: UploadFile = File(...), text: str = Form(...), engine: str = Form(...),
    ref_text: str = Form(""), language: str = Form(""), consent: bool = Form(False)
) -> dict[str, Any]:
    if not consent:
        raise HTTPException(status_code=400, detail="Permission to use the reference voice is required")
    if not text.strip() or len(text) > 10000 or not engine.strip():
        raise HTTPException(status_code=400, detail="Provide text (up to 10000 characters) and a cloning engine ID")
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if not raw or len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Reference audio must be 1 byte to 8 MiB")
    return await _create_job("clone", {
        "text": text, "engine": engine.strip()[:160], "ref_text": ref_text[:10000],
        "language": language[:20], "filename": Path(file.filename or "reference.wav").name,
        "content_type": file.content_type or "audio/wav",
        "audio_b64": base64.b64encode(raw).decode("ascii"),
    }, "clone.wav")


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_admin)])
async def get_job(job_id: str) -> dict[str, Any]:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired")
    return _public_job(job)


@app.get("/api/jobs/{job_id}/download", dependencies=[Depends(require_admin)])
async def download_job(job_id: str) -> Response:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired")
    if job["status"] != "succeeded":
        raise HTTPException(status_code=409, detail="The job has not completed")
    if job.get("result_bytes") is not None:
        safe_name = Path(job.get("filename") or "speech.wav").name
        return Response(
            content=job["result_bytes"], media_type=job.get("content_type") or "audio/wav",
            headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
        )
    if job.get("result_json") is not None:
        import json
        return Response(content=json.dumps(job["result_json"], ensure_ascii=False), media_type="application/json")
    raise HTTPException(status_code=404, detail="No result was returned")


@app.post("/api/jobs/{job_id}/retry", dependencies=[Depends(require_admin)])
async def retry_job(job_id: str) -> dict[str, Any]:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired")
    if job["status"] != "failed":
        raise HTTPException(status_code=409, detail="Only failed jobs can be retried")
    job.update(status="pending", error=None, worker_id=None, worker_name=None,
               result_bytes=None, result_json=None, updated_at=time.time())
    job["attempts"] += 1
    pending_jobs.append(job_id)
    await _dispatch_pending()
    return _public_job(job)


@app.delete("/api/jobs/{job_id}", dependencies=[Depends(require_admin)])
async def delete_job(job_id: str) -> dict[str, bool]:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] == "running":
        raise HTTPException(status_code=409, detail="A running job cannot be deleted")
    jobs.pop(job_id, None)
    return {"deleted": True}


@app.websocket("/ws/worker")
async def worker_socket(websocket: WebSocket) -> None:
    auth = websocket.headers.get("authorization", "")
    if not WORKER_TOKEN or not _same_secret(auth, f"Bearer {WORKER_TOKEN}"):
        await websocket.close(code=1008, reason="Worker token required")
        return

    await websocket.accept()
    worker_id = uuid.uuid4().hex[:8]
    worker = {
        "id": worker_id, "name": f"Worker-{worker_id}", "platform": "",
        "gpu": "Not reported", "voice_api": "http://127.0.0.1:3900",
        "connected_at": time.time(), "connected": True, "current_job": None,
        "queue": asyncio.Queue(),
    }
    workers[worker_id] = worker
    await websocket.send_json({"type": "connected", "worker_id": worker_id,
                               "message": "VoxMesh worker connected"})

    async def send_jobs() -> None:
        while True:
            packet = await worker["queue"].get()
            await websocket.send_json(packet)

    sender = asyncio.create_task(send_jobs())
    try:
        while True:
            message = await websocket.receive_json()
            kind = message.get("type")
            if kind == "hello":
                worker["name"] = str(message.get("name") or worker["name"])[:80]
                worker["platform"] = str(message.get("platform") or "")[:80]
                worker["gpu"] = str(message.get("gpu") or "Not reported")[:160]
                worker["voice_api"] = str(message.get("voice_api") or worker["voice_api"])[:200]
            elif kind == "heartbeat":
                worker["last_seen"] = time.time()
            elif kind == "result":
                jid = str(message.get("job_id") or "")
                job = jobs.get(jid)
                if not job or job.get("worker_id") != worker_id or job["status"] != "running":
                    continue
                if message.get("ok") is True:
                    if job["kind"] in ("tts", "clone"):
                        try:
                            result_bytes = base64.b64decode(message.get("data_b64") or "", validate=True)
                        except (ValueError, binascii.Error):
                            job.update(status="failed", error="Worker returned invalid audio data")
                        else:
                            if len(result_bytes) > MAX_RESULT_BYTES:
                                job.update(status="failed", error="Audio result exceeded the 16 MiB limit")
                            else:
                                job["result_bytes"] = result_bytes
                                job["content_type"] = str(message.get("content_type") or "audio/wav")[:100]
                                job["filename"] = Path(str(message.get("filename") or "speech.wav")).name
                                job.update(status="succeeded", error=None)
                    else:
                        result_json = message.get("result_json")
                        job["result_json"] = result_json if isinstance(
                            result_json, (dict, list, str, int, float, bool)
                        ) else {"text": str(result_json)}
                        job.update(status="succeeded", error=None)
                else:
                    job.update(status="failed", error=str(
                        message.get("error") or "Worker could not process the job"
                    )[:500])
                job["updated_at"] = time.time()
                worker["current_job"] = None
                await _dispatch_pending()
    except WebSocketDisconnect:
        pass
    except Exception:
        # Never expose internal tracebacks through the worker channel.
        pass
    finally:
        sender.cancel()
        worker["connected"] = False
        active_job = worker.get("current_job")
        if active_job and active_job in jobs and jobs[active_job]["status"] == "running":
            jobs[active_job].update(status="failed", error="Worker disconnected during the job",
                                    updated_at=time.time())
        workers.pop(worker_id, None)
        await _dispatch_pending()
