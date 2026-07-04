# ASCINE Project Context

This file is the compact operating brief for humans, LLMs, and coding agents working on ASCINE.
Use it as the first read when you need to understand what the project is, how it runs, what is already decided, and where to make changes safely.

## 1. Project Summary

ASCINE is a browser-based real-time ASCII and pixel video renderer.
It streams local video through a Python/FastAPI backend, converts frames into text or colored blocks, and renders them in a vanilla HTML/CSS/JS front end.
Audio is served separately from the backend so the browser can sync playback to the video stream.

Primary goals:
- Convert video into a typographic or pixel canvas in real time.
- Keep playback responsive enough for 24-30 FPS sources.
- Support playlists, folder playback, and per-video settings.
- Allow users to upload their own video after deployment.

## 2. Best Deployment Path

The current recommended live deployment path is Docker on a Linux host.
The repo now includes:
- `Dockerfile`
- `docker-compose.yml`
- `.dockerignore`

Why this is the preferred path:
- The app is not static-only; it needs Python, OpenCV, FFmpeg, and WebSockets.
- The backend must stay up continuously on a live host.
- The container can run in non-interactive mode with `--no-cli`.
- Upload storage can be mounted as a persistent volume.

Deployment entrypoint:
- `python stream_server.py --no-cli --host 0.0.0.0 --port ${PORT:-8000}`

Health check:
- `GET /healthz`

Useful runtime notes:
- `uploads/` is the runtime upload directory.
- `videos/` is still supported for local/self-hosted media.
- The container is meant to run without stdin interaction.

## 3. Runtime Architecture

The stack has three main layers:

### Backend
- File: `stream_server.py`
- Framework: FastAPI + Uvicorn
- Responsibilities:
  - Resolve source media from a file, folder, playlist, or upload.
  - Decode video frames with OpenCV.
  - Convert frames into ASCII or pixel payloads.
  - Serve `/`, `/audio`, `/ws`, `/upload`, `/logs`, `/healthz`.
  - Maintain playback queue state in `app.state`.

### Frontend
- Files: `index.html`, `style.css`, `app.js`
- Responsibilities:
  - Render the player UI.
  - Open a WebSocket to `/ws`.
  - Receive INIT metadata and frame payloads.
  - Render ASCII into a `<pre>` layer or pixels into a `<canvas>`.
  - Control playback settings and upload a new video.

### Packaging / Ops
- Files: `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `requirements.txt`
- Responsibilities:
  - Reproducible install and runtime environment.
  - Containerized deployment.
  - Persistent upload storage.

## 4. Current User-Facing Behavior

The browser UI includes:
- Settings dropdown for render mode, pixel mode, columns, rows, and volume.
- Playback overlay to initialize the stream.
- Upload control placed below the player container, not inside settings.
- Pause / resume controls.

The upload flow works like this:
- User selects a file from the UI.
- Front end posts multipart form data to `/upload`.
- Backend stores the file in `uploads/`.
- The queue is replaced or prepended with the uploaded media.
- Playback restarts against the newly uploaded source.

Supported upload extensions:
- `.mp4`
- `.mkv`
- `.avi`
- `.mov`
- `.webm`

## 5. Queue and Source Priority

Startup source selection in `stream_server.py`:
1. Playlist via `--playlist playlist.json`
2. Folder via `--folder videos`
3. Single positional video argument

Runtime upload activation path:
- Uploads arrive through `/upload` and replace or prepend the active queue.

Important details:
- Playlist entries can override mode, pixel, volume, cols, and rows.
- Folder playback preserves filesystem order.
- Uploaded files are stored with a unique prefix in `uploads/`.
- `resolve_video_path()` also checks `uploads/`.

## 6. Important Server Behaviors

Server entrypoint behavior was adjusted for live hosting:
- The app no longer depends on an interactive console loop for deployment.
- `--no-cli` disables the command loop explicitly.
- In non-interactive environments, the server stays alive by joining the server thread.
- If there is no local queue at startup, the app still boots and waits for uploaded media.

Existing endpoints:
- `/` serves the HTML UI.
- `/ws` streams frames.
- `/audio` streams audio for the active queue item.
- `/upload` stores and activates a new video.
- `/logs` returns buffered server logs.
- `/healthz` returns a simple JSON health response.

## 7. Front-End Rendering Model

The player supports two main render paths:
- ASCII mode: text is drawn in a `<pre>` and a selection layer is kept in sync.
- Pixel mode: the canvas is used directly with an `ImageData` buffer.

Playback control details:
- The browser waits for audio readiness before beginning frame rendering.
- The master clock is audio time when available, otherwise wall-clock time.
- The client drops late frames to keep sync.
- Volume changes update the audio element directly.

## 8. Repo Layout

Key files:
- `stream_server.py` - backend application and playback orchestration.
- `ascii_video_player2.py` - standalone terminal renderer and shared video decoding logic.
- `app.js` - browser-side streaming and rendering logic.
- `index.html` - UI shell.
- `style.css` - visual theme and layout.
- `playlist.json` - sample playlist format.
- `requirements.txt` - Python dependencies.
- `Dockerfile` - container build.
- `docker-compose.yml` - local/container deployment helper.
- `.gitignore` - ignores caches, local media, uploads, and build artifacts.
- `.dockerignore` - keeps container builds clean.
- `videos/.gitkeep` - keeps the videos directory tracked.

## 9. Working Conventions

When editing this repo:
- Prefer the smallest change that fixes the behavior.
- Do not remove user media or user-specific runtime files unless explicitly requested.
- Preserve the existing visual style unless the task is specifically redesign-related.
- Keep the deployment path Docker-friendly.
- Treat `uploads/` and `videos/` as runtime media locations, not source assets.
- Keep the backend non-interactive for live deployment use cases.

When adding features:
- Put server-controlled behavior in `stream_server.py`.
- Put browser interaction and rendering logic in `app.js`.
- Put visual layout and theme changes in `style.css`.
- Put user-facing workflow explanation in `README.md`.

## 10. Known Constraints and Risks

Technical constraints:
- OpenCV and FFmpeg must be available in the runtime.
- WebSocket support is required for playback.
- Long-running deployment should use a container or always-on host.
- The project is not suited to static-host-only providers.

Operational risks:
- Large uploads can fill disk space if no retention policy is added.
- High-resolution or high-FPS sources can exceed CPU limits.
- Browser autoplay/audio behavior can vary by browser.
- Uploaded files are currently stored on the host filesystem rather than object storage.

## 11. Recent Enhancements

- **Video Playback Buffering:** Implemented frame buffering for smoother real-time playback.
- **GUI Error Alerts:** Added a modal UI to gracefully present playback or server errors to the user.
- **Command-Line & GUI Parity:** Brought full feature parity between command-line arguments and GUI player settings (resolution, visual modes).
- **Upload Reliability:** Fixed issues with video uploading handling to ensure stable transitions when users upload new media.

## 12. Good Next Steps for Agents

If you are another agent reading this file, useful follow-up work usually falls into one of these buckets:
- Add input validation and size limits to `/upload`.
- Add retention or cleanup for old uploads.
- Add GitHub Actions for linting or syntax checks.
- Add a production deployment guide for a specific host.
- Add object storage support if the app needs persistent multi-user uploads.

## 13. Validation Checklist

Before considering a change complete, prefer to verify:
- `python stream_server.py --no-cli --host 0.0.0.0 --port 8000` boots successfully in deployment mode.
- The front end still parses with `node --check app.js`.
- The upload flow still restarts playback after a successful upload.
- The Docker image builds cleanly.

## 14. High-Level Summary For Agents

If you only remember one thing:
ASCINE is a Python-backed live media renderer, not a static web app.
Docker on Linux is the intended deployment path, and the backend must stay non-interactive so the website can remain online.
