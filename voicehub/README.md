# VoxMesh Hub

A free companion hub for the open-source VoiceStudio desktop app. It adds a lightweight remote-worker queue: computers that already run VoiceStudio locally can connect to the hub and execute speech jobs on their own CPU/GPU. Render hosts only the control plane; it does not run speech models.

## Current MVP

- Shared-secret admin and worker authentication.
- Multiple connected desktop workers over outbound secure WebSockets.
- Automatic dispatch to the next free worker.
- Remote text-to-speech through the VoiceStudio OpenAI-compatible speech endpoint.
- Remote audio transcription through the VoiceStudio OpenAI-compatible transcription endpoint.
- Retry failed jobs and download results from the browser.
- Short-lived in-memory jobs and results (one hour).

## Render deployment

The Render web service uses this directory as its root:
- Build: pip install -r requirements.txt
- Start: uvicorn app:app --host 0.0.0.0 --port $PORT
- Health check: /health
- Environment variables: HUB_ADMIN_TOKEN, HUB_WORKER_TOKEN

The deployment is designed for the free plan. It requires no database or model downloads.

## Windows worker

1. Install and open the free VoiceStudio desktop app on the computer with the GPU.
2. Confirm its local backend is available at http://127.0.0.1:3900.
3. Unpack the worker package and run start-worker.bat.
4. On first start, enter the VoxMesh server URL and worker token. The configuration is saved in worker.json beside the script.
5. Open the VoxMesh Hub in a browser, enter the admin token, and submit jobs.

The worker sends requests only to the configured local VoiceStudio API and only for the built-in TTS and transcription routes. It does not accept arbitrary shell commands.

## Free-tier limits and privacy

Render's free web service may sleep after inactivity. The service uses RAM only: worker connections, queued jobs, and results are lost when Render restarts or sleeps. Download results promptly. The hub caps uploaded audio at 8 MiB and returned audio at 16 MiB. Large or long jobs should be run locally in VoiceStudio.

The hub does not permanently store audio or transcripts. During a job, uploaded audio and results pass through server memory. Use only recordings you have permission to process. Voice/model licenses are separate from the software license; check each model's terms before commercial use.

This is an independent companion project and is not affiliated with or endorsed by VoiceStudio.
