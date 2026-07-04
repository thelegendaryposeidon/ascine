"""
stream_server.py
================
Streams the core Video-to-ASCII engine to the web via HTTP/WebSocket.
Dependencies: pip install fastapi uvicorn websockets python-multipart

Priority Order:
  1. --playlist playlist.json  → JSON file (per-video vol, mode, path)
  2. --folder ./videos         → folder scan (filesystem order, not alphabetical)
  3. positional video arg      → single video (legacy behavior)
"""

import asyncio
import subprocess
import json
import sys
import numpy as np
import cv2
from collections import deque
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, File, Form, UploadFile, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import uvicorn
import os
from uuid import uuid4
from websockets.exceptions import ConnectionClosed

# Import the existing engine (ascii_video_player2.py)
from ascii_video_player2 import VideoDecoder, AsciiMapper

app = FastAPI()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
SUPPORTED_VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm"}
LOG_BUFFER = deque(maxlen=200)
app.state.sessions = {}  # session_id -> { active_video, uploads, connected }

os.makedirs(UPLOAD_DIR, exist_ok=True)


def strip_ansi(text: str) -> str:
    return __import__("re").sub(r"\x1B\[[0-?]*[ -/]*[@-~]", "", text)


def log(message: str, *, store: bool = True) -> None:
    print(message)
    if store:
        for line in strip_ansi(str(message)).splitlines() or [""]:
            if line.strip():
                LOG_BUFFER.append(line)


async def delayed_remove(path: str, retries: int = 10, delay: float = 0.5) -> None:
    """Retries deleting a file in the background if it's currently locked by OpenCV."""
    for _ in range(retries):
        if not os.path.exists(path):
            return
        try:
            os.remove(path)
            return
        except OSError:
            await asyncio.sleep(delay)

def get_video_dimensions(path: str) -> tuple[int, int]:
    """Quickly probe a video file to get (width, height) without decoding frames."""
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        raise FileNotFoundError(f"Could not open video file: {path!r}")
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    cap.release()
    return w, h


def calc_auto_rows(cols: int, vid_w: int, vid_h: int, pixel_mode: bool) -> int:
    """
    Calculate rows from video aspect ratio.
    ASCII mode: characters are ~2x taller than wide, so divide by 2.
    Pixel mode: cells are square (CSS stretches), no correction needed.
    """
    ratio = vid_w / max(vid_h, 1)
    if pixel_mode:
        return max(1, round(cols / ratio))
    else:
        return max(1, round(cols / ratio / 2))

# Serve static files (style.css, app.js) from the project directory
app.mount("/static", StaticFiles(directory=BASE_DIR), name="static")
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

def get_html_content():
    html_path = os.path.join(os.path.dirname(__file__), "index.html")
    with open(html_path, "r", encoding="utf-8") as f:
        return f.read()

def resolve_video_path(video: str) -> str:
    """
    Resolves a video path by checking multiple locations in order:
      1. As-is (absolute or relative to CWD)
      2. Inside the project root (BASE_DIR)
      3. Inside BASE_DIR/videos/ subfolder
    Returns the first path that exists, or the original string if none found.
    """
    candidates = [
        video,
        os.path.join(BASE_DIR, video),
        os.path.join(BASE_DIR, "videos", os.path.basename(video)),
        os.path.join(UPLOAD_DIR, os.path.basename(video)),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return video  # Return original; error will be caught during playback


def is_supported_video(filename: str) -> bool:
    return os.path.splitext(filename.lower())[1] in SUPPORTED_VIDEO_EXTENSIONS


@app.post("/upload")
async def upload_video(
    file: UploadFile = File(...),
    mode: int = Form(1),
    pixel: bool = Form(False),
    cols: int = Form(0),
    rows: int = Form(0),
    vol: float = Form(1.0),
    palette: str = Form(""),
    loop: bool = Form(False),
    replace: bool = Form(True),
    session_id: str = Form(""),
):
    """Stores an uploaded video locally and makes it the active queue."""
    if not session_id:
        raise HTTPException(status_code=400, detail="Missing session_id")

    original_name = os.path.basename(file.filename or "")
    if not original_name or not is_supported_video(original_name):
        raise HTTPException(status_code=400, detail="Unsupported video type. Use mp4, mkv, avi, mov, or webm.")

    stem, ext = os.path.splitext(original_name)
    stored_name = f"{uuid4().hex}_{stem[:48].strip() or 'upload'}{ext.lower()}"
    stored_path = os.path.join(UPLOAD_DIR, stored_name)

    MAX_FILE_SIZE = 500 * 1024 * 1024  # 500 MB
    bytes_written = 0

    try:
        with open(stored_path, "wb") as target:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > MAX_FILE_SIZE:
                    target.close()
                    if os.path.exists(stored_path):
                        os.remove(stored_path)
                    raise HTTPException(status_code=413, detail="File too large. Maximum size is 500MB.")
                target.write(chunk)
    finally:
        await file.close()

    await asyncio.sleep(0.1)

    try:
        w, h = await asyncio.to_thread(get_video_dimensions, stored_path)
        if w == 0 or h == 0:
            raise Exception("Invalid dimensions")
    except Exception:
        if os.path.exists(stored_path):
            os.remove(stored_path)
        raise HTTPException(status_code=400, detail="Invalid or corrupt video file.")

    default_cols = cols if cols > 0 else (450 if pixel else 200)
    entry = {
        "video": stored_path,
        "mode": mode,
        "pixel": pixel,
        "vol": vol,
        "cols": default_cols,
        "rows": rows,
        "palette": palette,
        "loop": loop,
        "filename": original_name,
    }

    if session_id not in app.state.sessions:
        app.state.sessions[session_id] = {
            "queue": list(getattr(app.state, "queue", [])),
            "current_index": 0,
            "uploads": [],
            "connected": 0
        }
    
    session = app.state.sessions[session_id]

    if replace or not session.get("queue"):
        # Delete old uploads if replacing
        for old_upload in session.get("uploads", []):
            asyncio.create_task(delayed_remove(old_upload))
        session["uploads"] = [stored_path]
        session["queue"] = [entry]
        session["current_index"] = 0
    else:
        session["uploads"].append(stored_path)
        session["queue"].append(entry)

    return {
        "ok": True,
        "filename": original_name,
        "stored_as": stored_name,
        "video_url": f"/uploads/{stored_name}",
        "queue_length": len(session["queue"]),
    }

@app.get("/playlist")
async def get_playlist(session_id: str = ""):
    session = app.state.sessions.get(session_id, {})
    queue = session.get("queue", [])
    current_index = session.get("current_index", 0)
    
    items = []
    for item in queue:
        name = item.get("filename") or os.path.basename(item.get("video", "Unknown"))
        items.append({"name": name})
        
    return {"queue": items, "current_index": current_index}

@app.post("/play/{index}")
async def play_index(index: int, session_id: str = ""):
    session = app.state.sessions.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    
    queue = session.get("queue", [])
    if index < 0 or index >= len(queue):
        raise HTTPException(status_code=400, detail="Invalid index")
        
    session["current_index"] = index
    return {"ok": True, "current_index": index}

@app.post("/queue/clear")
async def clear_queue(session_id: str = ""):
    session = app.state.sessions.get(session_id)
    if session:
        session["queue"] = []
        session["current_index"] = 0
        for upload in session.get("uploads", []):
            asyncio.create_task(delayed_remove(upload))
        session["uploads"] = []
    return {"ok": True}

@app.post("/session/terminate")
async def terminate_session(session_id: str = ""):
    session = app.state.sessions.get(session_id)
    if session:
        for upload in session.get("uploads", []):
            asyncio.create_task(delayed_remove(upload))
        del app.state.sessions[session_id]
        log(f"Session {session_id} terminated and uploads flushed.")
    return {"ok": True}



































































# ── APP STATE ──────────────────────────────────────────────
# Queue is stored in app.state so the WebSocket endpoint can read it.
# current_index tracks which video is playing.
# loop flag controls infinite playback.
# ──────────────────────────────────────────────────────────

@app.get("/")
async def root():
    """Serves the Frontend (HTML/JS/CSS) file to the client."""
    return HTMLResponse(get_html_content())


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/logs")
async def logs():
    return {"lines": list(LOG_BUFFER)}


@app.get("/audio")
async def audio_stream(session_id: str = ""):
    """
    Extracts and streams audio from the currently active video entry.
    Server-side volume control via the entry's 'vol' field (0-5 scale).
      0 = Muted (FFmpeg never runs)
      1 = Normal (1.0x)
      5 = Double  (2.0x)
    """
    if session_id in app.state.sessions:
        session = app.state.sessions[session_id]
        queue = session.get("queue", [])
        current_index = session.get("current_index", 0)
        entry = queue[current_index] if 0 <= current_index < len(queue) else {}
    else:
        entry = getattr(app.state, "default_video", None) or {}

    vol_level  = entry.get("vol", 1)
    video_path = entry.get("video", "video.mp4")

    # vol 0 → skip audio entirely, no FFmpeg process
    if vol_level <= 0:
        from fastapi import Response
        return Response(status_code=204)

    if not os.path.exists(video_path):
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Video file not found")

    if vol_level <= 1.0:
        # Frontend volume (0.0 - 1.0)
        ffmpeg_vol = float(vol_level)
    else:
        # CLI volume (1 - 5)
        ffmpeg_vol = 1.0 + (vol_level - 1) * 0.25

    def audio_generator():
        process = subprocess.Popen(
            [
                "ffmpeg",
                "-i", video_path,
                "-vn",
                "-filter:a", f"volume={ffmpeg_vol}",
                "-acodec", "libmp3lame",
                "-ab", "128k",
                "-ar", "44100",
                "-f", "mp3",
                "-loglevel", "quiet",
                "pipe:1"
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL
        )
        try:
            while True:
                chunk = process.stdout.read(4096)
                if not chunk:
                    break
                yield chunk
        finally:
            process.stdout.close()
            process.wait()

    return StreamingResponse(
        audio_generator(),
        media_type="audio/mpeg",
        headers={"Accept-Ranges": "bytes"}
    )


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """
    Streams ASCII frames for every video in the queue.
    Advances to the next entry automatically when a video ends.
    Loops back to the start if --loop is set.
    """
    await websocket.accept()

    qp = websocket.query_params
    session_id = qp.get("session_id", "")
    
    if session_id and session_id not in app.state.sessions:
        app.state.sessions[session_id] = {
            "queue": list(getattr(app.state, "queue", [])),
            "current_index": 0,
            "uploads": [],
            "connected": 0
        }
    
    session = app.state.sessions.get(session_id, None)
    if session:
        session["connected"] += 1

    try:
        override_cols = int(qp.get('cols')) if qp.get('cols') is not None else None
    except ValueError:
        override_cols = None
    try:
        override_rows = int(qp.get('rows')) if qp.get('rows') is not None else None
    except ValueError:
        override_rows = None
    try:
        override_mode = int(qp.get('mode')) if qp.get('mode') is not None else None
    except ValueError:
        override_mode = None
    override_pixel = None
    if qp.get('pixel') is not None:
        override_pixel = True if qp.get('pixel') in ('1', 'true', 'True') else False
    
    override_vol = None
    if qp.get('vol') is not None:
        try:
            v = float(qp.get('vol'))
            if 0.0 <= v <= 1.0:
                override_vol = int(round(v * 5))
            else:
                override_vol = int(round(v))
        except ValueError:
            override_vol = None

    override_palette = qp.get('palette') if qp.get('palette') else None
    override_loop = None
    if qp.get('loop') is not None:
        override_loop = True if qp.get('loop') in ('1', 'true', 'True') else False

    if session:
        queue = session["queue"]
    else:
        queue = getattr(app.state, "queue", [])

    if not queue:
        await websocket.send_text("Error: No video in queue!")
        await websocket.close()
        return

    queue_index = session["current_index"] if session else 0

    try:
        while True:
            entry      = queue[queue_index]
            video_path = entry["video"]
            
            render_mode= override_mode if override_mode is not None else entry.get("mode", 1)
            pixel_mode = override_pixel if override_pixel is not None else entry.get("pixel", False)
            cols       = override_cols if override_cols is not None else entry.get("cols", 200)
            rows_cfg   = override_rows if override_rows is not None else entry.get("rows", 0)
            palette    = override_palette if override_palette is not None else entry.get("palette", getattr(app.state, "palette", None))
            loop       = override_loop if override_loop is not None else entry.get("loop", getattr(app.state, "loop", False))
            if override_vol is not None:
                entry['vol'] = override_vol

            if session:
                session["current_index"] = queue_index
            else:
                app.state.current_index = queue_index

            log(f"[PLAYING] ({queue_index + 1}/{len(queue)}) {video_path}  "
                  f"mode={render_mode}  pixel={pixel_mode}  vol={entry['vol']}")

            # ── Auto-calculate rows if not specified ──
            try:
                vid_w, vid_h = get_video_dimensions(video_path)
            except FileNotFoundError:
                await websocket.send_text(f"Error: '{video_path}' not found!")
                queue_index += 1
                if queue_index >= len(queue):
                    if loop:
                        queue_index = 0
                    else:
                        break
                continue

            if rows_cfg == 0:
                rows = calc_auto_rows(cols, vid_w, vid_h, pixel_mode)
                log(f"[AUTO] {vid_w}x{vid_h} → grid {cols}x{rows}")
            else:
                rows = rows_cfg

            try:
                decoder = VideoDecoder(video_path, cols, rows, skip_gray=pixel_mode)
            except FileNotFoundError:
                await websocket.send_text(f"Error: '{video_path}' not found!")
                queue_index += 1
                if queue_index >= len(queue):
                    if loop:
                        queue_index = 0
                    else:
                        break
                continue

            custom_palette_list = None
            if palette:
                if " " in palette.strip() and len(palette.split()) > 1:
                    custom_palette_list = palette.split()
                else:
                    custom_palette_list = list(palette)
        
            mapper       = AsciiMapper(palette=custom_palette_list)
            source_fps   = decoder.fps
            MAX_FPS      = 30
            char_byte_lut= np.array([ord(c) for c in mapper._lut], dtype=np.uint8)
            qb           = {5: 0, 4: 2, 3: 3, 2: 5}.get(render_mode, 0)

            # ── FPS DECIMATION ──
            # If source > 30 FPS, skip every Nth frame using grab() (no decode).
            # This halves CPU load for 60 FPS sources.
            if source_fps > MAX_FPS:
                skip_n = round(source_fps / MAX_FPS)  # e.g. 60/30 = 2
                effective_fps = source_fps / skip_n
            else:
                skip_n = 1
                effective_fps = source_fps
            frame_t = 1.0 / effective_fps

            await websocket.send_text(f"INIT:{effective_fps}:{render_mode}:{cols}:{rows}:{int(pixel_mode)}")
            if skip_n > 1:
                log(f"[FPS CAP] {source_fps} FPS → {effective_fps} FPS (skip every {skip_n} frames)")

            frame_buf = np.empty((rows, cols, 4), dtype=np.uint8) if render_mode > 1 else None

            import struct
            start_time = asyncio.get_event_loop().time()
            frame_index = 0

            # Pre-allocate send buffer WITH header space to avoid per-frame concat
            if pixel_mode:
                # Zero-Copy Pixel: 4-byte header + raw BGR (3 bytes per pixel)
                pixel_send_buf = bytearray(4 + rows * cols * 3)
            elif render_mode > 1:
                # ASCII Color: 4-byte header + [char,R,G,B] per pixel
                ascii_send_buf = bytearray(4 + rows * cols * 4)

            raw_frame_num = 0
            try:
                while True:
                    # ── FPS DECIMATION via grab() ──
                    # For 60→30 fps: grab (skip) 1 frame, then decode 1 frame.
                    # grab() is ~10x faster than read() because it skips decoding.
                    for _ in range(skip_n - 1):
                        if not decoder.grab():
                            break  # EOF reached during skip

                    try:
                        gray_frame, bgr_frame = next(decoder)
                    except StopIteration:
                        break

                    if pixel_mode:
                        # ── ZERO-COPY PIXEL MODE ──
                        # Send raw BGR bytes directly. No RGB conversion,
                        # no dummy 0xDB char, no intermediate numpy copies.
                        bgr_bytes = bgr_frame.tobytes()
                        struct.pack_into(">I", pixel_send_buf, 0, frame_index)
                        pixel_send_buf[4:] = bgr_bytes
                        await websocket.send_bytes(bytes(pixel_send_buf))
                    else:
                        indices = np.floor_divide(gray_frame, max(1, 256 // mapper._n))
                        np.clip(indices, 0, mapper._n - 1, out=indices)

                        if render_mode == 1:
                            char_matrix = mapper._lut[indices]
                            lines = [''.join(row) for row in char_matrix]
                            await websocket.send_text(f"{frame_index}\n" + '\n'.join(lines))
                        else:
                            char_codes = char_byte_lut[indices]
                            rgb = bgr_frame[:, :, ::-1]
                            if qb > 0:
                                rgb = (rgb >> qb) << qb
                            frame_buf[:, :, 0] = char_codes
                            frame_buf[:, :, 1:] = rgb
                            struct.pack_into(">I", ascii_send_buf, 0, frame_index)
                            ascii_send_buf[4:] = frame_buf.tobytes()
                            await websocket.send_bytes(bytes(ascii_send_buf))

                    elapsed = asyncio.get_event_loop().time() - start_time
                    wait = (frame_index * frame_t) - elapsed
                    if wait > 0:
                        await asyncio.sleep(wait)
                    else:
                        await asyncio.sleep(0)
                
                    frame_index += 1

            finally:
                decoder.release()

            queue_index += 1
            if queue_index >= len(queue):
                if loop:
                    queue_index = 0
                else:
                    break










    except (WebSocketDisconnect, ConnectionClosed):
        log("Client disconnected from the stream.")
    except Exception as e:
        import traceback
        err_msg = traceback.format_exc()
        log(f"[ERROR] Engine crashed: {err_msg}")
        try:
            await websocket.send_text(f"Error: Render engine crashed -> {str(e)}")
        except:
            pass
    finally:
        if session:
            session["connected"] -= 1
            if session["connected"] <= 0:
                # Cleanup session after 10s if no reconnect
                async def cleanup_session():
                    await asyncio.sleep(10)
                    if session["connected"] <= 0 and session_id in app.state.sessions:
                        log(f"Cleaning up session {session_id}")
                        for upload in session.get("uploads", []):
                            if os.path.exists(upload):
                                try:
                                    os.remove(upload)
                                except OSError:
                                    pass
                        del app.state.sessions[session_id]
                asyncio.create_task(cleanup_session())


ASCII_LOGO = "\033[36m" + r"""
 $$$$$$\   $$$$$$\   $$$$$$\  $$$$$$\ $$\   $$\ $$$$$$$$\ 
$$  __$$\ $$  __$$\ $$  __$$\ \_$$  _|$$$\  $$ |$$  _____|
$$ /  $$ |$$ /  \__|$$ /  \__|  $$ |  $$$$\ $$ |$$ |      
$$$$$$$$ |\$$$$$$\  $$ |        $$ |  $$ $$\$$ |$$$$$\    
$$  __$$ | \____$$\ $$ |        $$ |  $$ \$$$$ |$$  __|   
$$ |  $$ |$$\   $$ |$$ |  $$\   $$ |  $$ |\$$$ |$$ |      
$$ |  $$ |\$$$$$$  |\$$$$$$  |$$$$$$\ $$ | \$$ |$$$$$$$$\ 
\__|  \__| \______/  \______/ \______|\__|  \__|\________|
""" + "\033[0m"

HELP_TEXT = "\033[1;37m" + """
╔═══════════════════════════════════════════════════╗
║               ASCINE  —  COMMANDS                 ║
╠═══════════════════════════════════════════════════╣
║                                                   ║
║  \033[36m/help\033[1;37m      Show this help message               ║
║  \033[36m/status\033[1;37m    Show current server & playback info  ║
║  \033[36m/quit\033[1;37m      Stop the server and exit             ║
║                                                   ║
╠═══════════════════════════════════════════════════╣
║             CLI LAUNCH OPTIONS                    ║
╠═══════════════════════════════════════════════════╣
║                                                   ║
║  \033[33m─── Source ───\033[1;37m                                  ║
║  \033[32mvideo\033[1;37m          Path to a single video file      ║
║  \033[32m--playlist\033[1;37m     JSON playlist file               ║
║  \033[32m--folder\033[1;37m       Play all videos in a folder      ║
║                                                   ║
║  \033[33m─── Render ───\033[1;37m                                  ║
║  \033[32m--mode\033[1;37m  \033[35m1-5\033[1;37m    Color quality                    ║
║     1=B&W  2=512c  3=32Kc  4=262Kc  5=16M        ║
║  \033[32m--pixel\033[1;37m        Pixel block mode (with mode 2-5) ║
║  \033[32m--cols\033[1;37m  \033[35mN\033[1;37m      Grid columns  (default: 200)     ║
║  \033[32m--rows\033[1;37m  \033[35mN\033[1;37m      Grid rows     (default: auto)    ║
║                                                   ║
║  \033[33m─── Playback ───\033[1;37m                                ║
║  \033[32m--vol\033[1;37m   \033[35m0-5\033[1;37m    Volume (0=mute, 1=normal, 5=2x)  ║
║  \033[32m--loop\033[1;37m         Loop the playlist infinitely     ║
║                                                   ║
║  \033[33m─── Server ───\033[1;37m                                  ║
║  \033[32m--port\033[1;37m  \033[35mN\033[1;37m      Server port    (default: 8000)    ║
║                                                   ║
╚═══════════════════════════════════════════════════╝
""" + "\033[0m"


def print_status():
    """Prints current server status."""
    entry = getattr(app.state, "default_video", None)
    cols  = getattr(app.state, "cols", 0)
    rows  = getattr(app.state, "rows", 0)

    log(f"\n\033[1;37m{'═'*55}\033[0m", store=False)
    if entry:
        px = ' \033[35m[PIXEL]\033[0m' if entry.get('pixel') else ''
        cols = entry.get('cols', cols)
        rows = entry.get('rows', rows)
        log(f" \033[32m▶\033[0m \033[1mVideo\033[0m      : \033[36m{entry['video']}\033[0m")
        log(f" \033[32m▶\033[0m \033[1mSettings\033[0m   : mode={entry['mode']}{px} vol={entry['vol']}")
    res_str = f"{cols}x{rows}" if rows > 0 else f"{cols}x(auto)"
    log(f" \033[32m▶\033[0m \033[1mResolution\033[0m : {res_str}")

    log(f"\033[1;37m{'═'*55}\033[0m\n", store=False)


def command_loop():
    """Interactive command listener — runs in main thread alongside uvicorn."""
    log(f" \033[90mType \033[36m/help\033[90m for available commands.\033[0m\n", store=False)
    while True:
        try:
            cmd = input().strip().lower()
            if cmd in ('/help', 'help'):
                log(HELP_TEXT, store=False)
            elif cmd in ('/status', 'status'):
                print_status()
            elif cmd in ('/quit', 'quit', 'exit'):
                log("\n \033[33m⏹  Shutting down ASCINE...\033[0m\n")
                os._exit(0)
            elif cmd:
                log(f" \033[90mUnknown command: '{cmd}'. Type \033[36m/help\033[90m for options.\033[0m")
        except (EOFError, KeyboardInterrupt):
            log("\n \033[33m⏹  Shutting down ASCINE...\033[0m\n")
            os._exit(0)


if __name__ == "__main__":
    import argparse
    import os
    import threading
    
    # Enable ANSI escape sequences on Windows
    os.system("")

    parser = argparse.ArgumentParser(
        description=f"{ASCII_LOGO}\nReal-Time ASCII Web Server\n"
                    "Stream local videos to your browser with high performance ASCII and Pixel rendering.",
        formatter_class=argparse.RawTextHelpFormatter
    )

    # ── Source ──
    src = parser.add_argument_group('\033[33mSource\033[0m')
    src.add_argument(
        "video",
        nargs="?",
        default=None,
        help="Single video file to stream"
    )

    # ── Render ──
    render = parser.add_argument_group('\033[33mRender\033[0m')
    render.add_argument(
        "--mode",
        type=int, choices=[1, 2, 3, 4, 5], default=1,
        help="Color quality: 1=B&W  2=512c  3=32Kc  4=262Kc  5=16M Ultra"
    )
    render.add_argument(
        "--pixel",
        action="store_true", default=False,
        help="Pixel mode: replaces ASCII characters with colored blocks (combine with --mode 2-5)"
    )
    render.add_argument("--cols", type=int, default=None, help="Grid columns (default: 200 for text, 450 for pixel)")
    render.add_argument("--rows", type=int, default=0,   help="Grid rows    (default: auto from video aspect ratio)")
    render.add_argument("--palette", default=None, help="Custom character palette, space-separated or continuous string")

    # ── Playback ──
    playback = parser.add_argument_group('\033[33mPlayback\033[0m')
    playback.add_argument(
        "--vol",
        type=int, default=1,
        help="Volume 0-5  (0=muted, 1=normal, 5=double)"
    )
    playback.add_argument(
        "--loop", action="store_true", default=False,
        help="Loop the playlist infinitely"
    )

    # ── Server ──
    srv = parser.add_argument_group('\033[33mServer\033[0m')
    srv.add_argument("--host", default="0.0.0.0", help="Server host (default: 0.0.0.0)")
    srv.add_argument("--port", type=int, default=8000, help="Server port (default: 8000)")
    srv.add_argument("--no-cli", action="store_true", default=False, help="Disable the interactive console loop")

    args = parser.parse_args()

    # Validate: --pixel requires color mode (2-5)
    if args.pixel and args.mode == 1:
        log("[ERROR] --pixel requires a color mode (--mode 2-5). B&W mode is text-only.")
        exit(1)

    global_default_cols = args.cols if args.cols is not None else (450 if args.pixel else 200)
    if args.video:
        app.state.default_video = {"video": resolve_video_path(args.video), "mode": args.mode, "vol": args.vol, "pixel": args.pixel, "cols": global_default_cols, "rows": args.rows}
    else:
        app.state.default_video = None
    global_default_cols     = args.cols if args.cols is not None else (450 if args.pixel else 200)
    app.state.cols          = global_default_cols
    app.state.rows          = args.rows
    app.state.loop          = args.loop
    app.state.palette       = args.palette

    queue = [app.state.default_video] if getattr(app.state, "default_video", None) else []
    app.state.queue = queue

    interactive = sys.stdin.isatty() and not args.no_cli

    # ── High FPS Warning ──
    if getattr(app.state, "default_video", None):
        cap = cv2.VideoCapture(app.state.default_video['video'])
        if cap.isOpened():
            fps = cap.get(cv2.CAP_PROP_FPS)
            cap.release()
            if fps > 35:
                log("\n\033[1;33m[WARNING] High FPS Source(s) Detected:\033[0m", store=False)
                log(f"  - \033[36m{app.state.default_video['video']}\033[0m is \033[1;31m{fps:.1f} FPS\033[0m")
        log("\033[33mASCINE is optimized for 24-30 FPS cinematic playback.")
        log("High FPS videos will automatically be decimated to ~30 FPS,")
        log("but performance may still drop depending on the system's CPU.")
        log("For optimal performance, we recommend using 30 FPS source videos.\033[0m\n", store=False)

        if interactive:
            while True:
                choice = input("\033[1mDo you want to continue anyway? (y/n): \033[0m").strip().lower()
                if choice == 'y':
                    break
                elif choice == 'n':
                    log("Exiting...")
                    exit(0)
        else:
            log("[DEPLOY] Non-interactive mode: skipping high-FPS confirmation.")

    # ── Startup Banner ──
    log(ASCII_LOGO, store=False)
    log(f"\033[1;37m{'═'*55}\033[0m", store=False)
    log(f" \033[32m▶\033[0m \033[1mQueue\033[0m     : {len(queue)} video(s)")
    log(f" \033[32m▶\033[0m \033[1mLoop\033[0m      : {'ON' if args.loop else 'OFF'}")
    res_str = f"{global_default_cols}x{args.rows}" if args.rows > 0 else f"{global_default_cols}x(auto)"
    log(f" \033[32m▶\033[0m \033[1mResolution\033[0m: {res_str}")
    log(f" \033[32m▶\033[0m \033[1mDefault\033[0m   : mode={args.mode} | pixel={'ON' if args.pixel else 'OFF'} | vol={args.vol}")
    log(f"\033[1;37m{'─'*55}\033[0m", store=False)
    if queue:
        for i, entry in enumerate(queue, 1):
            px = ' \033[35m[PIXEL]\033[0m' if entry.get('pixel') else ''
            log(f"  {i:2}. \033[36m{entry['video']}\033[0m  (mode={entry['mode']}{px} vol={entry['vol']})")
    else:
        log("  (no local video source configured; waiting for upload)")
    log(f"\033[1;37m{'═'*55}\033[0m\n", store=False)
    log(f" \033[1;32m🚀 Server live →\033[0m \033[4;36mhttp://localhost:{args.port}\033[0m\n")

    # ── Run server in background thread, command loop in main thread ──
    server_thread = threading.Thread(
        target=uvicorn.run,
        args=(app,),
        kwargs={
            "host": args.host,
            "port": args.port,
            "ws_ping_interval": None,
            "ws_ping_timeout": None,
            "log_level": "warning",
        },
        daemon=True
    )
    server_thread.start()
    if interactive:
        command_loop()
    else:
        server_thread.join()
